from datetime import datetime, timezone

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Query
from patient_management_system.database import (
    counters_collection,
    diagnoses_collection,
    doctors_collection,
    patients_collection,
    prescriptions_collection,
    visits_collection,
)
from patient_management_system.models import (
    Diagnosis,
    Doctor,
    Patient,
    Prescription,
    QueueEntry,
    Visit,
    VisitCreate,
    VisitStatus,
    VisitSummary,
    VisitUpdate,
)
from pymongo import ReturnDocument

router = APIRouter()

_ALLOWED_TRANSITIONS = {
    VisitStatus.waiting: {VisitStatus.in_consultation, VisitStatus.cancelled},
    VisitStatus.in_consultation: {VisitStatus.diagnosed, VisitStatus.cancelled},
    VisitStatus.diagnosed: {VisitStatus.completed, VisitStatus.cancelled},
    VisitStatus.completed: set(),
    VisitStatus.cancelled: set(),
}


def _parse_object_id(value: str, not_found_detail: str) -> ObjectId:
    """Validate an id from the URL/body and return an ObjectId."""
    if not ObjectId.is_valid(value):
        raise HTTPException(status_code=404, detail=not_found_detail)
    return ObjectId(value)


def _to_visit(doc: dict) -> Visit:
    """Convert a MongoDB visit document into a Visit response model."""
    return Visit(
        id=str(doc["_id"]),
        patient_id=str(doc["patient_id"]),
        doctor_id=str(doc["doctor_id"]) if doc.get("doctor_id") else None,
        symptoms=doc.get("symptoms", []),
        queue_number=doc["queue_number"],
        status=doc["status"],
        visit_date=doc["visit_date"],
        created_at=doc["created_at"],
        updated_at=doc["updated_at"],
    )


def _jsonable(doc: dict) -> dict:
    """Map a Mongo document to Pydantic input: _id → id, ObjectIds → strings."""
    result: dict = {}
    for key, value in doc.items():
        if key == "_id":
            result["id"] = str(value)
        elif isinstance(value, ObjectId):
            result[key] = str(value)
        else:
            result[key] = value
    return result


def _today() -> str:
    return datetime.now().date().isoformat()


def _next_queue_number(visit_date: str) -> int:
    """Atomically increment the daily queue counter and return the new value."""
    counter = counters_collection.find_one_and_update(
        {"_id": f"queue-{visit_date}"},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return counter["seq"]


@router.post("/visits", response_model=Visit, status_code=201)
def create_visit(visit: VisitCreate) -> Visit:
    patient_oid = _parse_object_id(visit.patient_id, "Patient not found")
    if patients_collection.find_one({"_id": patient_oid}) is None:
        raise HTTPException(status_code=404, detail="Patient not found")

    doctor_oid = None
    if visit.doctor_id:
        doctor_oid = _parse_object_id(visit.doctor_id, "Doctor not found")
        if doctors_collection.find_one({"_id": doctor_oid}) is None:
            raise HTTPException(status_code=404, detail="Doctor not found")

    now = datetime.now(timezone.utc)
    visit_date = _today()
    doc = {
        "patient_id": patient_oid,
        "doctor_id": doctor_oid,
        "symptoms": visit.symptoms,
        "queue_number": _next_queue_number(visit_date),
        "status": VisitStatus.waiting.value,
        "visit_date": visit_date,
        "created_at": now,
        "updated_at": now,
    }
    result = visits_collection.insert_one(doc)
    return _to_visit(visits_collection.find_one({"_id": result.inserted_id}))


@router.get("/visits", response_model=list[Visit])
def get_visits(
    date: str | None = Query(default=None, description="Filter by YYYY-MM-DD"),
    status: VisitStatus | None = Query(default=None),
    patient_id: str | None = Query(default=None),
) -> list[Visit]:
    query: dict = {}
    if date:
        query["visit_date"] = date
    if status:
        query["status"] = status.value
    if patient_id:
        query["patient_id"] = _parse_object_id(patient_id, "Patient not found")

    docs = visits_collection.find(query).sort(
        [("visit_date", -1), ("queue_number", 1)]
    )
    return [_to_visit(doc) for doc in docs]


@router.get("/queue", response_model=list[QueueEntry])
def get_queue(
    date: str | None = Query(default=None, description="Defaults to today"),
    status: VisitStatus = Query(default=VisitStatus.waiting),
) -> list[QueueEntry]:
    visit_date = date or _today()
    pipeline = [
        {"$match": {"visit_date": visit_date, "status": status.value}},
        {"$sort": {"queue_number": 1}},
        {
            "$lookup": {
                "from": "patients",
                "localField": "patient_id",
                "foreignField": "_id",
                "as": "patient",
            }
        },
        {"$unwind": {"path": "$patient", "preserveNullAndEmptyArrays": True}},
    ]

    entries: list[QueueEntry] = []
    for doc in visits_collection.aggregate(pipeline):
        patient = doc.get("patient") or {}
        entries.append(
            QueueEntry(
                visit_id=str(doc["_id"]),
                queue_number=doc["queue_number"],
                patient_id=str(doc["patient_id"]),
                patient_name=patient.get("name", "Unknown"),
                status=doc["status"],
                created_at=doc["created_at"],
            )
        )
    return entries


@router.get("/visits/{visit_id}", response_model=Visit)
def get_visit(visit_id: str) -> Visit:
    doc = visits_collection.find_one(
        {"_id": _parse_object_id(visit_id, "Visit not found")}
    )
    if doc is None:
        raise HTTPException(status_code=404, detail="Visit not found")
    return _to_visit(doc)


def _build_visit_summary(visit_doc: dict) -> VisitSummary:
    """Build a visit summary from an already-loaded visit document."""
    visit_oid = visit_doc["_id"]
    patient_doc = patients_collection.find_one({"_id": visit_doc["patient_id"]})
    doctor_doc = (
        doctors_collection.find_one({"_id": visit_doc["doctor_id"]})
        if visit_doc.get("doctor_id")
        else None
    )
    diagnosis_doc = diagnoses_collection.find_one({"visit_id": visit_oid})
    prescription_doc = (
        prescriptions_collection.find_one({"diagnosis_id": diagnosis_doc["_id"]})
        if diagnosis_doc
        else None
    )

    return VisitSummary(
        visit_id=str(visit_oid),
        queue_number=visit_doc["queue_number"],
        status=visit_doc["status"],
        visit_date=visit_doc["visit_date"],
        symptoms=visit_doc.get("symptoms", []),
        created_at=visit_doc["created_at"],
        updated_at=visit_doc["updated_at"],
        patient=Patient.model_validate(_jsonable(patient_doc)) if patient_doc else None,
        doctor=Doctor.model_validate(_jsonable(doctor_doc)) if doctor_doc else None,
        diagnosis=(
            Diagnosis.model_validate(_jsonable(diagnosis_doc)) if diagnosis_doc else None
        ),
        prescription=(
            Prescription.model_validate(_jsonable(prescription_doc))
            if prescription_doc
            else None
        ),
    )


@router.get("/visits/{visit_id}/summary", response_model=VisitSummary)
def get_visit_summary(visit_id: str) -> VisitSummary:
    """Return one visit with its patient, doctor, diagnosis and prescription."""
    visit_oid = _parse_object_id(visit_id, "Visit not found")
    visit_doc = visits_collection.find_one({"_id": visit_oid})
    if visit_doc is None:
        raise HTTPException(status_code=404, detail="Visit not found")
    return _build_visit_summary(visit_doc)


@router.get("/patients/{patient_id}/history", response_model=list[VisitSummary])
def get_patient_history(patient_id: str) -> list[VisitSummary]:
    """Return every visit for a patient using the existing summary shape."""
    patient_oid = _parse_object_id(patient_id, "Patient not found")
    if patients_collection.find_one({"_id": patient_oid}) is None:
        raise HTTPException(status_code=404, detail="Patient not found")

    visit_docs = visits_collection.find({"patient_id": patient_oid}).sort(
        [("visit_date", -1), ("queue_number", 1)]
    )
    return [_build_visit_summary(doc) for doc in visit_docs]


@router.patch("/visits/{visit_id}", response_model=Visit)
def update_visit(visit_id: str, update: VisitUpdate) -> Visit:
    visit_oid = _parse_object_id(visit_id, "Visit not found")
    doc = visits_collection.find_one({"_id": visit_oid})
    if doc is None:
        raise HTTPException(status_code=404, detail="Visit not found")

    changes = update.model_dump(exclude_unset=True)

    if changes.get("doctor_id") is not None:
        doctor_oid = _parse_object_id(changes["doctor_id"], "Doctor not found")
        if doctors_collection.find_one({"_id": doctor_oid}) is None:
            raise HTTPException(status_code=404, detail="Doctor not found")
        changes["doctor_id"] = doctor_oid

    if changes.get("status") is not None:
        new_status = changes["status"]
        current_status = VisitStatus(doc["status"])
        if new_status not in _ALLOWED_TRANSITIONS[current_status]:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Cannot change status from '{current_status.value}' "
                    f"to '{new_status.value}'"
                ),
            )
        changes["status"] = new_status.value

    changes["updated_at"] = datetime.now(timezone.utc)
    visits_collection.update_one({"_id": visit_oid}, {"$set": changes})
    return _to_visit(visits_collection.find_one({"_id": visit_oid}))
