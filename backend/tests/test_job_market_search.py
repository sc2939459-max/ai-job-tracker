import asyncio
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
                params={
                    "country": "United Kingdom",
                    "experience": "2-5 years",
                    "resume_id": self.resume_id,
                },
            )

        self.assertEqual(response.status_code, 200)
        jobs = response.json()["jobs"]
        self.assertEqual([job["id"] for job in jobs], ["python", "analyst"])
        self.assertEqual([job["resume_match_score"] for job in jobs], [100, 50])
        self.assertEqual(fetch_jobs.await_args.kwargs["country"], "United Kingdom")
        self.assertEqual(fetch_jobs.await_args.kwargs["experience"], "2-5 years")
        self.assertEqual(response.json()["experience"], "2-5 years")

    def test_search_does_not_allow_another_users_resume(self):
        response = self.client.get(
            "/api/job-market/search",
            params={"resume_id": self.other_resume_id},
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "Selected resume not found")

    def test_worldwide_search_aggregates_supported_countries(self):
        async def country_results(country_name, country_code, **kwargs):
            return {
                "count": 10,
                "results": [{
                    "id": country_code,
                    "created": "2026-12-18T00:00:00Z",
                    "_search_country": country_name,
                }],
            }

        with (
            patch.object(job_market, "ADZUNA_APP_ID", "test-id"),
            patch.object(job_market, "ADZUNA_APP_KEY", "test-key"),
            patch.object(
                job_market,
                "_fetch_adzuna_country_jobs",
                new=AsyncMock(side_effect=country_results),
            ) as fetch_country,
        ):
            data = asyncio.run(job_market.fetch_adzuna_jobs(
                query="Developer",
                location="",
                country="Worldwide",
                page=2,
                results_per_page=3,
            ))

        self.assertEqual(fetch_country.await_count, len(job_market.COUNTRY_CODES))
        self.assertEqual(data["count"], len(job_market.COUNTRY_CODES) * 10)
        self.assertEqual(len(data["results"]), 3)
        self.assertTrue(all(job["_search_country"] for job in data["results"]))

    def test_selected_experience_is_sent_to_adzuna_search(self):
        class FakeAdzunaClient:
            params = None

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def get(self, _url, params):
                self.params = params
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: {"count": 0, "results": []},
                )

        fake_client = FakeAdzunaClient()
        with (
            patch.object(job_market, "ADZUNA_APP_ID", "test-id"),
            patch.object(job_market, "ADZUNA_APP_KEY", "test-key"),
            patch.object(job_market.httpx, "AsyncClient", return_value=fake_client),
        ):
            data = asyncio.run(job_market.fetch_adzuna_jobs(
                query="Python Developer",
                location="London",
                country="United Kingdom",
                experience="0-1 years",
            ))

        self.assertEqual(data["count"], 0)
        self.assertEqual(fake_client.params["what"], "Python Developer")
        self.assertEqual(fake_client.params["where"], "London")
        self.assertEqual(
            fake_client.params["what_or"],
            job_market.EXPERIENCE_SEARCH_TERMS["0-1 years"],
        )
