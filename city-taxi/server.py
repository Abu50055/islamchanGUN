import os
from datetime import datetime, timedelta, timezone
import bcrypt
import jwt
from fastapi import Depends, FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect, status
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session

from database import Account, Base, Bid, BidIn, LoginIn, RegisterIn, Ride, RideIn, engine, get_db

Base.metadata.create_all(bind=engine)

JWT_SECRET = "my-custom-taxi-secret-key-2026"
JWT_ALGO = "HS256"

app = FastAPI(title="CityTaxi Service")
bearer = HTTPBearer(auto_error=False)

def hash_pw(raw: str) -> str:
    return bcrypt.hashpw(raw.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")

def verify_pw(raw: str, hashed: str) -> bool:
    return bcrypt.checkpw(raw.encode("utf-8"), hashed.encode("utf-8"))

def make_token(user: Account) -> str:
    data = {
        "uid": user.id,
        "login": user.login,
        "type": user.account_type,
        "exp": datetime.now(timezone.utc) + timedelta(hours=24),
    }
    return jwt.encode(data, JWT_SECRET, algorithm=JWT_ALGO)

def decode_user(token: str, db: Session) -> Account:
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
        uid = int(payload["uid"])
    except Exception:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Неверный токен")

    user = db.query(Account).filter(Account.id == uid).first()
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Аккаунт не найден")
    return user

def get_current_user(
    creds: HTTPAuthorizationCredentials = Depends(bearer),
    db: Session = Depends(get_db),
) -> Account:
    if not creds:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Токен отсутствует")
    return decode_user(creds.credentials, db)

def require_type(acc_type: str):
    def check(user: Account = Depends(get_current_user)) -> Account:
        if user.account_type != acc_type:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Доступ запрещён для этой роли")
        return user

    return check

class SocketHub:
    def __init__(self):
        self.clients: dict[int, list[WebSocket]] = {}

    async def connect(self, uid: int, ws: WebSocket):
        await ws.accept()
        self.clients.setdefault(uid, []).append(ws)

    def disconnect(self, uid: int, ws: WebSocket):
        if uid in self.clients and ws in self.clients[uid]:
            self.clients[uid].remove(ws)

    async def send_user(self, uid: int, event: str, data: dict):
        broken = []
        for ws in self.clients.get(uid, []):
            try:
                await ws.send_json({"type": event, "payload": data})
            except Exception:
                broken.append(ws)
        for ws in broken:
            self.disconnect(uid, ws)

    async def send_role(self, db: Session, acc_type: str, event: str, data: dict):
        for u in db.query(Account).filter(Account.account_type == acc_type).all():
            await self.send_user(u.id, event, data)

hub = SocketHub()

@app.post("/api/auth/register")
def register(body: RegisterIn, db: Session = Depends(get_db)):
    if db.query(Account).filter(Account.login == body.login).first():
        raise HTTPException(400, "Этот логин уже занят")
    user = Account(login=body.login, hashed_password=hash_pw(body.password), account_type=body.account_type)
    db.add(user)
    db.commit()
    db.refresh(user)
    return {"access_token": make_token(user), "account_type": user.account_type, "login": user.login}

@app.post("/api/auth/login")
def login(body: LoginIn, db: Session = Depends(get_db)):
    user = db.query(Account).filter(Account.login == body.login).first()
    if not user or not verify_pw(body.password, user.hashed_password):
        raise HTTPException(401, "Неверный логин или пароль")
    return {"access_token": make_token(user), "account_type": user.account_type, "login": user.login}
@app.post("/api/rides")
async def create_ride(body: RideIn, client: Account = Depends(require_type("client")), db: Session = Depends(get_db)):
    ride = Ride(
        client_id=client.id,
        pickup_address=body.pickup_address,
        dropoff_address=body.dropoff_address,
        fare=body.fare,
        comment=body.comment or "",
    )
    db.add(ride)
    db.commit()
    db.refresh(ride)

    await hub.send_role(
        db,
        "driver",
        "ride_published",
        {"id": ride.id, "pickup_address": ride.pickup_address, "dropoff_address": ride.dropoff_address, "fare": ride.fare},
    )
    return {"ride_id": ride.id, "state": ride.state}

@app.get("/api/rides/client-history")
def client_history(client: Account = Depends(require_type("client")), db: Session = Depends(get_db)):
    rides = db.query(Ride).filter(Ride.client_id == client.id).order_by(Ride.id.desc()).all()
    res = []
    for r in rides:
        bids = (
            db.query(Bid, Account.login)
            .join(Account, Bid.driver_id == Account.id)
            .filter(Bid.ride_id == r.id)
            .all()
        )
        res.append(
            {
                "id": r.id,
                "pickup_address": r.pickup_address,
                "dropoff_address": r.dropoff_address,
                "fare": r.fare,
                "comment": r.comment,
                "state": r.state,
                "driver_id": r.driver_id,
                "bids": [
                    {
                        "id": b.id,
                        "driver_id": b.driver_id,
                        "driver_login": d_login,
                        "proposed_fare": b.proposed_fare,
                        "arrival_minutes": b.arrival_minutes,
                    }
                    for b, d_login in bids
                ],
            }
        )
    return res

@app.post("/api/rides/{ride_id}/confirm-bid/{bid_id}")
async def confirm_bid(
    ride_id: int, bid_id: int, client: Account = Depends(require_type("client")), db: Session = Depends(get_db)
):
    ride = db.query(Ride).filter(Ride.id == ride_id).first()
    if not ride or ride.client_id != client.id:
        raise HTTPException(403, "Это не ваша поездка")
    if ride.state != "searching":
        raise HTTPException(400, "Поездка уже не в поиске")

    bid = db.query(Bid).filter(Bid.id == bid_id, Bid.ride_id == ride_id).first()
    if not bid:
        raise HTTPException(404, "Отклик не найден")

    ride.state = "active"
    ride.driver_id = bid.driver_id
    ride.fare = bid.proposed_fare
    db.commit()

    await hub.send_user(bid.driver_id, "bid_confirmed", {"ride_id": ride.id})
    await hub.send_role(db, "driver", "ride_taken", {"ride_id": ride.id, "driver_id": bid.driver_id})
    return {"status": "confirmed"}

@app.post("/api/rides/{ride_id}/cancel")
async def cancel_ride(ride_id: int, client: Account = Depends(require_type("client")), db: Session = Depends(get_db)):
    ride = db.query(Ride).filter(Ride.id == ride_id).first()
    if not ride or ride.client_id != client.id:
        raise HTTPException(403, "Это не ваша поездка")
    if ride.state in ("finished", "canceled"):
        raise HTTPException(400, "Поездку уже нельзя отменить")

    ride.state = "canceled"
    db.commit()
    await hub.send_role(db, "driver", "ride_taken", {"ride_id": ride.id})
    return {"status": "canceled"}

@app.get("/api/rides/driver-feed")
def driver_feed(driver: Account = Depends(require_type("driver")), db: Session = Depends(get_db)):
    rides = (
        db.query(Ride)
        .filter((Ride.state == "searching") | ((Ride.state == "active") & (Ride.driver_id == driver.id)))
        .order_by(Ride.id.desc())
        .all()
    )
    my_bids = {b.ride_id for b in db.query(Bid).filter(Bid.driver_id == driver.id).all()}
    return [
        {
            "id": r.id,
            "pickup_address": r.pickup_address,
            "dropoff_address": r.dropoff_address,
            "fare": r.fare,
            "comment": r.comment,
            "state": r.state,
            "assigned_to_me": r.driver_id == driver.id,
            "bid_sent": r.id in my_bids,
        }
        for r in rides
    ]

@app.post("/api/rides/{ride_id}/bids")
async def send_bid(
    ride_id: int, body: BidIn, driver: Account = Depends(require_type("driver")), db: Session = Depends(get_db)
):
    ride = db.query(Ride).filter(Ride.id == ride_id).first()
    if not ride or ride.state != "searching":
        raise HTTPException(400, "Заказ уже недоступен")
    if db.query(Bid).filter(Bid.ride_id == ride_id, Bid.driver_id == driver.id).first():
        raise HTTPException(400, "Вы уже откликнулись на этот заказ")

    bid = Bid(
        ride_id=ride_id,
        driver_id=driver.id,
        proposed_fare=body.proposed_fare,
        arrival_minutes=body.arrival_minutes,
    )
    db.add(bid)
    db.commit()
    db.refresh(bid)

    await hub.send_user(
        ride.client_id,
        "bid_received",
        {"ride_id": ride.id, "driver_login": driver.login, "proposed_fare": bid.proposed_fare},
    )
    return {"bid_id": bid.id}

@app.post("/api/rides/{ride_id}/finish")
async def finish_ride(ride_id: int, driver: Account = Depends(require_type("driver")), db: Session = Depends(get_db)):
    ride = db.query(Ride).filter(Ride.id == ride_id).first()
    if not ride or ride.driver_id != driver.id:
        raise HTTPException(403, "Это не ваш заказ")
    if ride.state != "active":
        raise HTTPException(400, "Поездка не активна")

    ride.state = "finished"
    db.commit()
    await hub.send_user(ride.client_id, "ride_finished", {"ride_id": ride.id})
    return {"status": "finished"}

@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket, token: str = Query(...), db: Session = Depends(get_db)):
    user = decode_user(token, db)
    await hub.connect(user.id, ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        hub.disconnect(user.id, ws)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
static_dir = os.path.join(BASE_DIR, "static")

if os.path.isdir(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.get("/")
def home():
    return RedirectResponse("/static/index.html")

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("server:app", host="127.0.0.1", port=8000, reload=True)
