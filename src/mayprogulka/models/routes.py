from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime


class RouteCreateRequest(BaseModel):
    year: int
    name: str
    distance: float
    description: Optional[str] = None
    is_active: bool = True
    code: Optional[str] = None


class RouteUpdateRequest(BaseModel):
    year: Optional[int] = None
    name: Optional[str] = None
    distance: Optional[float] = None
    description: Optional[str] = None
    is_active: Optional[bool] = None
    map_url: Optional[str] = None
    code: Optional[str] = None
    photo_url: Optional[str] = None
    route_file_url: Optional[str] = None


class RouteResponse(BaseModel):
    id: int
    year: int
    name: str
    distance: float
    description: Optional[str] = None
    is_active: bool
    map_url: Optional[str] = None
    code: Optional[str] = None
    photo_url: Optional[str] = None
    route_file_url: Optional[str] = None

    class Config:
        from_attributes = True


class RouteListResponse(BaseModel):
    routes: list[RouteResponse]


class MapUploadResponse(BaseModel):
    map_url: str


class RouteMediaResponse(BaseModel):
    route_id: int
    photo_url: Optional[str] = None
    route_file_url: Optional[str] = None
    map_url: Optional[str] = None


class CsvImportError(BaseModel):
    row: int
    error: str


class RouteCsvImportResponse(BaseModel):
    created: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list[CsvImportError] = []