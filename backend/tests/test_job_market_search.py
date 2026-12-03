import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "job-market-test-signing-key-that-is-at-least-32-characters")

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.deps import get_current_user
from app.models import ResumeVersion, User
from app.routers import job_market


class JobMarketSearchTests(unittest.TestCase):
    def setUp(self):
        self.client, self.engine, self.resume_id, self.other_resume_id = self.create_test_client()

    def tearDown(self):
        self.client.close()
        self.engine.dispose()

    def create_test_client(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=engine)
        session_factory = sessionmaker(bind=engine)

        with session_factory() as db:
            user = User(name="Candidate", email="candidate@example.test", password_hash="test")
            other_user = User(name="Other Candidate", email="other@example.test", password_hash="test")
            db.add_all([user, other_user])
            db.commit()
            db.refresh(user)
            db.refresh(other_user)
            resume = ResumeVersion(user_id=user.id, name="Selected resume", skills=["Python", "SQL"])
            other_resume = ResumeVersion(user_id=other_user.id, name="Private resume", skills=["Java"])
            db.add_all([resume, other_resume])
            db.commit()
            resume_id = resume.id
            other_resume_id = other_resume.id
            user_id = user.id

        app = FastAPI()
        app.include_router(job_market.router, prefix="/api")

        def override_db():
            db = session_factory()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=user_id)
        return TestClient(app), engine, resume_id, other_resume_id


    def test_search_ranks_listings_for_selected_resume_and_country(self):
        provider_results = {
            "count": 2,
            "results": [
                {
                    "id": "analyst",
                    "title": "Data Analyst",
                    "description": "Use Excel and SQL to prepare reports.",
                    "company": {"display_name": "Analyst Co"},
                    "location": {"display_name": "London"},
                },
                {
                    "id": "python",
                    "title": "Python Developer",
                    "description": "Build services with Python and SQL.",
                    "company": {"display_name": "Python Co"},
                    "location": {"display_name": "London"},
                },
            ],
        }

        with patch.object(
            job_market,
            "fetch_adzuna_jobs",
            new=AsyncMock(return_value=provider_results),
        ) as fetch_jobs:
            response = self.client.get(
                "/api/job-market/search",
                params={"country": "United Kingdom", "resume_id": self.resume_id},
            )

        self.assertEqual(response.status_code, 200)
        jobs = response.json()["jobs"]
        self.assertEqual([job["id"] for job in jobs], ["python", "analyst"])
        self.assertEqual([job["resume_match_score"] for job in jobs], [100, 50])
        self.assertEqual(fetch_jobs.await_args.kwargs["country"], "United Kingdom")

    def test_search_does_not_allow_another_users_resume(self):
        response = self.client.get(
            "/api/job-market/search",
            params={"resume_id": self.other_resume_id},
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "Selected resume not found")
