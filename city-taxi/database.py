from typing import Literal, Optional
from pydantic import BaseModel, Field
from sqlalchemy import Column, ForeignKey, Integer, String, UniqueConstraint, create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

DB_URL = "sqlite:///./city_taxi.db"
engine = create_engine(DB_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

class Base(DeclarativeBase):
    pass

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

class Account(Base):
    __tablename__ = "accounts"

    id = Column(Integer, primary_key=True, index=True)
    login = Column(String(50), unique=True, index=True, nullable=False)
    hashed_password = Column(String, nullable=False)
    account_type = Column(String(20), nullable=False)

class Ride(Base):
    __tablename__ = "rides"

    id = Column(Integer, primary_key=True, index=True)
    client_id = Column(Integer, ForeignKey("accounts.id"), nullable=False)
    driver_id = Column(Integer, ForeignKey("accounts.id"), nullable=True)
    pickup_address = Column(String(200), nullable=False)
    dropoff_address = Column(String(200), nullable=False)
    comment = Column(String(250), default="", nullable=False)
    fare = Column(Integer, nullable=False)
    state = Column(String(20), default="searching", nullable=False)

class Bid(Base):
    __tablename__ = "bids"

    id = Column(Integer, primary_key=True, index=True)
    ride_id = Column(Integer, ForeignKey("rides.id"), nullable=False)
    driver_id = Column(Integer, ForeignKey("accounts.id"), nullable=False)
    proposed_fare = Column(Integer, nullable=False)
    arrival_minutes = Column(Integer, nullable=False)

    __table_args__ = (UniqueConstraint("ride_id", "driver_id", name="uq_ride_driver_bid"),)

class RegisterIn(BaseModel):
    login: str = Field(min_length=3, max_length=50)
    password: str = Field(min_length=4)
    account_type: Literal["client", "driver"] = "client"

class LoginIn(BaseModel):
    login: str
    password: str

class RideIn(BaseModel):
    pickup_address: str = Field(min_length=2, max_length=200)
    dropoff_address: str = Field(min_length=2, max_length=200)
    fare: int = Field(gt=0)
    comment: Optional[str] = Field(default="", max_length=250)

class BidIn(BaseModel):
    proposed_fare: int = Field(gt=0)
    arrival_minutes: int = Field(ge=1, le=120)
