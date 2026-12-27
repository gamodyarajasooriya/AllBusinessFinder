"""SQLAlchemy database layer, ToS-aware cache, jobs store, and usage ledger.

Uses SQLite (WAL mode) by default for Stage 1 and switches cleanly to
PostgreSQL / Supabase via the DATABASE_URL environment variable in Stage 2.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    case,
    create_engine,
    delete,
    event,
    func,
    select,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


DEFAULT_DB_PATH = Path("data/app.db")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy ORM models."""


class TenantModel(Base):
    __tablename__ = "tenants"

    tenant_id = Column(String(64), primary_key=True)
    name = Column(String(160), nullable=False)
    default_profile_id = Column(String(64), nullable=False, default="bsl_tours")
    monthly_budget_usd = Column(Float, nullable=True)
    monthly_credit_cap = Column(Integer, nullable=True)
    allowed_strategies_json = Column(Text, nullable=False, default="[]")
    share_public_cache = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utc_now)


class JobModel(Base):
    __tablename__ = "jobs"

    job_id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), ForeignKey("tenants.tenant_id"), nullable=False, default="default")
    profile_id = Column(String(64), nullable=False, default="bsl_tours")
    mode = Column(String(24), nullable=False, default="enrich")
    strategy = Column(String(40), nullable=False, default="cost_optimized")
    filename = Column(String(255), nullable=False, default="")
    source_bytes = Column(LargeBinary, nullable=True)
    status = Column(String(24), nullable=False, default="queued")
    stop_requested = Column(Boolean, nullable=False, default=False)
    stop_reason = Column(Text, nullable=False, default="")
    total = Column(Integer, nullable=False, default=0)
    completed = Column(Integer, nullable=False, default=0)
    last_activity = Column(Text, nullable=False, default="")
    active_provider = Column(String(64), nullable=False, default="")
    estimated_cost_usd = Column(Float, nullable=False, default=0.0)
    actual_cost_usd = Column(Float, nullable=False, default=0.0)
    max_budget_usd = Column(Float, nullable=True)
    error = Column(Text, nullable=False, default="")
    meta_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utc_now)
    finished_at = Column(DateTime(timezone=True), nullable=True)


class JobResultModel(Base):
    __tablename__ = "job_results"

    id = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(String(64), ForeignKey("jobs.job_id", ondelete="CASCADE"), nullable=False, index=True)
    row_index = Column(Integer, nullable=False)
    row_number = Column(Integer, nullable=False, default=0)
    payload_json = Column(Text, nullable=False)

    __table_args__ = (Index("ix_job_results_job_row", "job_id", "row_index", unique=True),)


class CacheEntryModel(Base):
    __tablename__ = "cache_entries"

    cache_key = Column(String(255), primary_key=True)
    tenant_id = Column(String(64), nullable=False, default="shared", index=True)
    profile_id = Column(String(64), nullable=False, index=True)
    profile_version = Column(String(32), nullable=False)
    strategy = Column(String(40), nullable=False)
    provider = Column(String(64), nullable=False)
    requested_fields_hash = Column(String(32), nullable=False)
    normalized_query = Column(Text, nullable=False)
    source_provider = Column(String(64), nullable=False)
    policy_type = Column(String(40), nullable=False, default="standard")
    place_id = Column(String(255), nullable=False, default="")
    payload_json = Column(Text, nullable=False)
    fetched_at = Column(DateTime(timezone=True), nullable=False, default=_utc_now)
    expires_at = Column(DateTime(timezone=True), nullable=True, index=True)


class DomainCacheModel(Base):
    __tablename__ = "domain_cache"

    cache_key = Column(String(255), primary_key=True)
    domain = Column(String(255), nullable=False, index=True)
    requested_fields_hash = Column(String(32), nullable=False, default="")
    payload_json = Column(Text, nullable=False)
    fetched_at = Column(DateTime(timezone=True), nullable=False, default=_utc_now)
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)


class ApiUsageLedgerModel(Base):
    __tablename__ = "api_usage_ledger"

    id = Column(Integer, primary_key=True, autoincrement=True)
    tenant_id = Column(String(64), nullable=False, default="default", index=True)
    job_id = Column(String(64), nullable=True, index=True)
    provider = Column(String(64), nullable=False, index=True)
    endpoint = Column(String(64), nullable=False, default="")
    units = Column(Integer, nullable=False, default=1)
    credits = Column(Integer, nullable=False, default=0)
    est_cost_usd = Column(Float, nullable=False, default=0.0)
    cache_hit = Column(Boolean, nullable=False, default=False)
    status_code = Column(Integer, nullable=True)
    note = Column(Text, nullable=False, default="")
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utc_now, index=True)


class ProviderBalanceModel(Base):
    __tablename__ = "provider_balances"

    provider = Column(String(64), primary_key=True)
    starting_balance_credits = Column(Integer, nullable=True)
    starting_balance_usd = Column(Float, nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=_utc_now)
    note = Column(Text, nullable=False, default="")


def resolve_database_url(db_url: str | None = None, db_path: Path | str | None = None) -> str:
    """Resolve DATABASE_URL with SQLite fallback for Stage 1 local development."""
    if db_url:
        return db_url
    env_url = os.getenv("DATABASE_URL", "").strip()
    if env_url:
        return env_url
    target = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{target.resolve().as_posix()}"


def _configure_sqlite_pragmas(engine: Engine) -> None:
    if not str(engine.url).startswith("sqlite"):
        return

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_conn: Any, _connection_record: Any) -> None:
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA busy_timeout=5000;")
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.close()


def normalize_cache_query(query: str, location: str = "", country_code: str = "") -> str:
    """Normalize search text so minor spacing/case differences share a cache key."""
    parts = [query.strip().lower(), location.strip().lower(), country_code.strip().lower()]
    return " ".join(" ".join(p.split()) for p in parts if p)


def build_cache_key(
    *,
    normalized_query: str,
    strategy: str,
    provider: str,
    requested_fields_hash: str,
    profile_version: str,
    tenant_scope: str = "shared",
) -> str:
    """Build a deterministic composite cache key (freshness is stored in DB columns, NOT the key)."""
    canonical = json.dumps(
        {
            "t": tenant_scope,
            "q": normalized_query,
            "s": strategy,
            "p": provider,
            "f": requested_fields_hash,
            "v": profile_version,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    return f"{strategy}:{provider}:{digest}"


def build_domain_cache_key(domain: str, requested_fields_hash: str = "") -> str:
    clean = domain.lower().strip().removeprefix("www.")
    raw = f"{clean}|{requested_fields_hash}"
    return f"dom:{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]}"


class Storage:
    """Repository facade over SQLAlchemy for jobs, ToS-aware cache, and cost ledger."""

    def __init__(
        self,
        db_url: str | None = None,
        db_path: Path | str | None = None,
        auto_create: bool = True,
    ) -> None:
        self.database_url = resolve_database_url(db_url=db_url, db_path=db_path)
        connect_args = {"check_same_thread": False} if self.database_url.startswith("sqlite") else {}
        self.engine = create_engine(self.database_url, future=True, connect_args=connect_args)
        _configure_sqlite_pragmas(self.engine)
        self.SessionLocal = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)
        if auto_create:
            self.init_schema()

    def init_schema(self) -> None:
        Base.metadata.create_all(self.engine)
        self.ensure_default_tenant()

    def dispose(self) -> None:
        self.engine.dispose()

    def ensure_default_tenant(self) -> None:
        with self.SessionLocal() as session:
            existing = session.get(TenantModel, "default")
            if existing is None:
                session.add(
                    TenantModel(
                        tenant_id="default",
                        name="Default Workspace",
                        default_profile_id="bsl_tours",
                        allowed_strategies_json=json.dumps(
                            ["free_only", "cost_optimized", "serper_first", "google_places_first"]
                        ),
                        share_public_cache=True,
                    )
                )
                session.commit()

    def get_tenant(self, tenant_id: str = "default") -> TenantModel | None:
        with self.SessionLocal() as session:
            return session.get(TenantModel, tenant_id)

    def upsert_tenant(
        self,
        *,
        tenant_id: str,
        name: str,
        default_profile_id: str = "bsl_tours",
        monthly_budget_usd: float | None = None,
        monthly_credit_cap: int | None = None,
        allowed_strategies: list[str] | None = None,
        share_public_cache: bool = True,
    ) -> TenantModel:
        with self.SessionLocal() as session:
            row = session.get(TenantModel, tenant_id)
            if row is None:
                row = TenantModel(tenant_id=tenant_id, name=name)
                session.add(row)
            row.name = name
            row.default_profile_id = default_profile_id
            row.monthly_budget_usd = monthly_budget_usd
            row.monthly_credit_cap = monthly_credit_cap
            if allowed_strategies is not None:
                row.allowed_strategies_json = json.dumps(allowed_strategies)
            row.share_public_cache = share_public_cache
            session.commit()
            session.refresh(row)
            return row

    # ------------------------------------------------------------------ Cache
    def get_cache(self, cache_key: str, *, allow_expired: bool = False) -> dict[str, Any] | None:
        """Retrieve a valid (non-expired) cached lookup payload, or None."""
        now = _utc_now()
        with self.SessionLocal() as session:
            entry = session.get(CacheEntryModel, cache_key)
            if entry is None:
                return None
            exp = _as_utc(entry.expires_at)
            if not allow_expired and exp is not None and exp <= now:
                return None
            # Never return content payload from a place_id-only ToS entry
            if entry.policy_type == "google_places_place_id":
                return None
            try:
                data = json.loads(entry.payload_json)
            except json.JSONDecodeError:
                return None
            data["_cache_meta"] = {
                "fetched_at": _as_utc(entry.fetched_at).isoformat() if entry.fetched_at else "",
                "expires_at": exp.isoformat() if exp else "",
                "policy_type": entry.policy_type,
                "source_provider": entry.source_provider,
            }
            return data

    def get_google_place_id(self, cache_key: str) -> str:
        """Return an indefinitely cached Google place_id (ToS-exempt reference ID)."""
        pid_key = f"pid:{cache_key}"
        with self.SessionLocal() as session:
            entry = session.get(CacheEntryModel, pid_key)
            return entry.place_id if entry and entry.place_id else ""

    def set_cache(
        self,
        *,
        cache_key: str,
        tenant_scope: str,
        profile_id: str,
        profile_version: str,
        strategy: str,
        provider: str,
        requested_fields_hash: str,
        normalized_query: str,
        source_provider: str,
        payload: dict[str, Any],
        ttl_days: int = 14,
        google_places_temp_hours: int = 24,
        place_id: str = "",
    ) -> None:
        """Save a lookup result with explicit freshness metadata and Google Places ToS enforcement."""
        if not payload or payload.get("provider") == "None (No public match)":
            return

        now = _utc_now()
        clean_payload = {k: v for k, v in payload.items() if k != "_cache_meta"}
        is_google_places = source_provider.lower().startswith("google") or provider == "google_places"
        pid = place_id or str(clean_payload.get("place_id") or "").strip()

        with self.SessionLocal() as session:
            # Always keep place_id indefinitely (exempt under Google Maps Platform ToS)
            if is_google_places and pid:
                pid_key = f"pid:{cache_key}"
                pid_row = session.get(CacheEntryModel, pid_key)
                if pid_row is None:
                    pid_row = CacheEntryModel(
                        cache_key=pid_key,
                        tenant_id=tenant_scope,
                        profile_id=profile_id,
                        profile_version=profile_version,
                        strategy=strategy,
                        provider=provider,
                        requested_fields_hash=requested_fields_hash,
                        normalized_query=normalized_query,
                        source_provider=source_provider,
                        policy_type="google_places_place_id",
                        place_id=pid,
                        payload_json=json.dumps({"place_id": pid}),
                        fetched_at=now,
                        expires_at=None,
                    )
                    session.add(pid_row)
                else:
                    pid_row.place_id = pid
                    pid_row.fetched_at = now

            if is_google_places:
                # Never warehouse Google Places content long-term.
                if google_places_temp_hours <= 0:
                    session.commit()
                    return
                policy_type = "google_places_temp"
                expires_at = now + timedelta(hours=google_places_temp_hours)
            else:
                policy_type = "standard"
                expires_at = now + timedelta(days=max(1, ttl_days))

            row = session.get(CacheEntryModel, cache_key)
            if row is None:
                row = CacheEntryModel(
                    cache_key=cache_key,
                    tenant_id=tenant_scope,
                    profile_id=profile_id,
                    profile_version=profile_version,
                    strategy=strategy,
                    provider=provider,
                    requested_fields_hash=requested_fields_hash,
                    normalized_query=normalized_query,
                    source_provider=source_provider,
                    policy_type=policy_type,
                    place_id=pid,
                    payload_json=json.dumps(clean_payload, ensure_ascii=False),
                    fetched_at=now,
                    expires_at=expires_at,
                )
                session.add(row)
            else:
                row.tenant_id = tenant_scope
                row.profile_id = profile_id
                row.profile_version = profile_version
                row.source_provider = source_provider
                row.policy_type = policy_type
                row.place_id = pid
                row.payload_json = json.dumps(clean_payload, ensure_ascii=False)
                row.fetched_at = now
                row.expires_at = expires_at
            session.commit()

    def get_domain_cache(self, domain: str, requested_fields_hash: str = "") -> dict[str, Any] | None:
        """Return cached public website extraction for a domain if still fresh."""
        key = build_domain_cache_key(domain, requested_fields_hash)
        now = _utc_now()
        with self.SessionLocal() as session:
            entry = session.get(DomainCacheModel, key)
            if entry is None:
                return None
            exp = _as_utc(entry.expires_at)
            if exp is not None and exp <= now:
                return None
            try:
                return json.loads(entry.payload_json)
            except json.JSONDecodeError:
                return None

    def set_domain_cache(
        self,
        domain: str,
        payload: dict[str, Any],
        *,
        requested_fields_hash: str = "",
        ttl_days: int = 14,
    ) -> None:
        key = build_domain_cache_key(domain, requested_fields_hash)
        now = _utc_now()
        expires_at = now + timedelta(days=max(1, ttl_days))
        with self.SessionLocal() as session:
            row = session.get(DomainCacheModel, key)
            if row is None:
                row = DomainCacheModel(
                    cache_key=key,
                    domain=domain.lower().strip().removeprefix("www."),
                    requested_fields_hash=requested_fields_hash,
                    payload_json=json.dumps(payload, ensure_ascii=False),
                    fetched_at=now,
                    expires_at=expires_at,
                )
                session.add(row)
            else:
                row.payload_json = json.dumps(payload, ensure_ascii=False)
                row.fetched_at = now
                row.expires_at = expires_at
            session.commit()

    def purge_expired_cache(self) -> int:
        """Delete expired cache entries (never deletes place_id-only entries where expires_at IS NULL)."""
        now = _utc_now()
        with self.SessionLocal() as session:
            r1 = session.execute(
                delete(CacheEntryModel).where(
                    CacheEntryModel.expires_at.is_not(None),
                    CacheEntryModel.expires_at <= now,
                )
            )
            r2 = session.execute(delete(DomainCacheModel).where(DomainCacheModel.expires_at <= now))
            session.commit()
            return int((r1.rowcount or 0) + (r2.rowcount or 0))

    def import_legacy_json_cache(
        self,
        json_path: Path | str = Path("cache/lookup_cache.json"),
        *,
        profile_id: str = "bsl_tours",
        profile_version: str = "legacy",
        requested_fields_hash: str = "legacy",
        ttl_days: int = 14,
    ) -> int:
        """One-time import of non-Google-Places entries from legacy flat JSON cache."""
        path = Path(json_path)
        if not path.exists():
            return 0
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return 0
        if not isinstance(raw, dict):
            return 0

        imported = 0
        for legacy_key, payload in raw.items():
            if not isinstance(payload, dict):
                continue
            prov_label = str(payload.get("provider") or "")
            if "google places" in prov_label.lower() or str(legacy_key).startswith("google_places::"):
                continue  # Skip Google Places content per ToS
            if prov_label == "None (No public match)":
                continue
            parts = str(legacy_key).split("::", 1)
            mode = parts[0] if len(parts) == 2 else "free_web"
            query = parts[1] if len(parts) == 2 else str(legacy_key)
            strategy = "serper_first" if mode == "serper" else "free_only"
            ck = build_cache_key(
                normalized_query=normalize_cache_query(query),
                strategy=strategy,
                provider=mode,
                requested_fields_hash=requested_fields_hash,
                profile_version=profile_version,
                tenant_scope="shared",
            )
            self.set_cache(
                cache_key=ck,
                tenant_scope="shared",
                profile_id=profile_id,
                profile_version=profile_version,
                strategy=strategy,
                provider=mode,
                requested_fields_hash=requested_fields_hash,
                normalized_query=normalize_cache_query(query),
                source_provider=prov_label or mode,
                payload=payload,
                ttl_days=ttl_days,
            )
            imported += 1
        return imported

    # ------------------------------------------------------------------ Jobs
    def create_job(
        self,
        *,
        job_id: str,
        tenant_id: str = "default",
        profile_id: str = "bsl_tours",
        mode: str = "enrich",
        strategy: str = "cost_optimized",
        filename: str = "",
        source_bytes: bytes | None = None,
        total: int = 0,
        estimated_cost_usd: float = 0.0,
        max_budget_usd: float | None = None,
        meta: dict[str, Any] | None = None,
    ) -> JobModel:
        self.ensure_default_tenant()
        with self.SessionLocal() as session:
            job = JobModel(
                job_id=job_id,
                tenant_id=tenant_id,
                profile_id=profile_id,
                mode=mode,
                strategy=strategy,
                filename=filename,
                source_bytes=source_bytes,
                status="running",
                total=total,
                estimated_cost_usd=estimated_cost_usd,
                max_budget_usd=max_budget_usd,
                meta_json=json.dumps(meta or {}, ensure_ascii=False),
            )
            session.add(job)
            session.commit()
            session.refresh(job)
            return job

    def get_job(self, job_id: str) -> JobModel | None:
        with self.SessionLocal() as session:
            return session.get(JobModel, job_id)

    def list_jobs(self, tenant_id: str | None = None, limit: int = 50) -> list[JobModel]:
        with self.SessionLocal() as session:
            stmt = select(JobModel).order_by(JobModel.created_at.desc()).limit(limit)
            if tenant_id:
                stmt = stmt.where(JobModel.tenant_id == tenant_id)
            return list(session.scalars(stmt).all())

    def update_job(self, job_id: str, **fields: Any) -> None:
        with self.SessionLocal() as session:
            job = session.get(JobModel, job_id)
            if job is None:
                return
            for k, v in fields.items():
                if hasattr(job, k):
                    setattr(job, k, v)
            session.commit()

    def request_stop(self, job_id: str, reason: str = "Stopped by user") -> bool:
        with self.SessionLocal() as session:
            job = session.get(JobModel, job_id)
            if job is None:
                return False
            job.stop_requested = True
            job.stop_reason = reason
            session.commit()
            return True

    def is_stop_requested(self, job_id: str) -> bool:
        with self.SessionLocal() as session:
            job = session.get(JobModel, job_id)
            return bool(job.stop_requested) if job else False

    def save_job_result(self, job_id: str, row_index: int, row_number: int, payload: dict[str, Any]) -> None:
        with self.SessionLocal() as session:
            stmt = select(JobResultModel).where(
                JobResultModel.job_id == job_id,
                JobResultModel.row_index == row_index,
            )
            existing = session.scalars(stmt).first()
            serialized = json.dumps(payload, ensure_ascii=False)
            if existing is None:
                session.add(
                    JobResultModel(
                        job_id=job_id,
                        row_index=row_index,
                        row_number=row_number,
                        payload_json=serialized,
                    )
                )
            else:
                existing.row_number = row_number
                existing.payload_json = serialized
            session.commit()

    def get_job_results(self, job_id: str) -> list[dict[str, Any]]:
        with self.SessionLocal() as session:
            stmt = (
                select(JobResultModel)
                .where(JobResultModel.job_id == job_id)
                .order_by(JobResultModel.row_index.asc())
            )
            rows = session.scalars(stmt).all()
            return [json.loads(r.payload_json) for r in rows]

    # ------------------------------------------------------------------ Usage Ledger & Balances
    def record_usage(
        self,
        *,
        tenant_id: str = "default",
        job_id: str | None = None,
        provider: str,
        endpoint: str = "",
        units: int = 1,
        credits: int = 0,
        est_cost_usd: float = 0.0,
        cache_hit: bool = False,
        status_code: int | None = None,
        note: str = "",
    ) -> None:
        with self.SessionLocal() as session:
            session.add(
                ApiUsageLedgerModel(
                    tenant_id=tenant_id,
                    job_id=job_id,
                    provider=provider,
                    endpoint=endpoint,
                    units=units,
                    credits=credits,
                    est_cost_usd=est_cost_usd,
                    cache_hit=cache_hit,
                    status_code=status_code,
                    note=note,
                )
            )
            session.commit()

    def get_usage_summary(
        self,
        tenant_id: str = "default",
        job_id: str | None = None,
        since: datetime | None = None,
    ) -> dict[str, Any]:
        with self.SessionLocal() as session:
            stmt = select(
                ApiUsageLedgerModel.provider,
                func.sum(ApiUsageLedgerModel.units),
                func.sum(ApiUsageLedgerModel.credits),
                func.sum(ApiUsageLedgerModel.est_cost_usd),
                func.sum(case((ApiUsageLedgerModel.cache_hit.is_(True), ApiUsageLedgerModel.units), else_=0)),
            ).where(ApiUsageLedgerModel.tenant_id == tenant_id)
            if job_id:
                stmt = stmt.where(ApiUsageLedgerModel.job_id == job_id)
            if since:
                stmt = stmt.where(ApiUsageLedgerModel.created_at >= since)
            stmt = stmt.group_by(ApiUsageLedgerModel.provider)

            by_provider: dict[str, dict[str, Any]] = {}
            total_calls = 0
            total_credits = 0
            total_cost = 0.0
            total_cache_hits = 0

            for prov, units, creds, cost, hits in session.execute(stmt).all():
                u = int(units or 0)
                c = int(creds or 0)
                usd = round(float(cost or 0.0), 6)
                h = int(hits or 0)
                by_provider[str(prov)] = {
                    "calls": u,
                    "credits": c,
                    "est_cost_usd": usd,
                    "cache_hits": h,
                }
                total_calls += u
                total_credits += c
                total_cost += usd
                total_cache_hits += h

            return {
                "total_calls": total_calls,
                "total_credits": total_credits,
                "total_cost_usd": round(total_cost, 6),
                "total_cache_hits": total_cache_hits,
                "by_provider": by_provider,
            }

    def set_provider_balance(
        self,
        provider: str,
        *,
        starting_balance_credits: int | None = None,
        starting_balance_usd: float | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        now = _utc_now()
        with self.SessionLocal() as session:
            row = session.get(ProviderBalanceModel, provider)
            if row is None:
                row = ProviderBalanceModel(provider=provider)
                session.add(row)
            row.starting_balance_credits = starting_balance_credits
            row.starting_balance_usd = starting_balance_usd
            row.updated_at = now
            row.note = note
            session.commit()
        return self.get_provider_balances().get(provider, {})

    def get_provider_balances(self) -> dict[str, dict[str, Any]]:
        """Return manually configured starting balances minus locally logged usage since update."""
        out: dict[str, dict[str, Any]] = {}
        with self.SessionLocal() as session:
            rows = session.scalars(select(ProviderBalanceModel)).all()
            for row in rows:
                updated_at = _as_utc(row.updated_at) or _utc_now()
                stmt = select(
                    func.sum(ApiUsageLedgerModel.credits),
                    func.sum(ApiUsageLedgerModel.est_cost_usd),
                ).where(
                    ApiUsageLedgerModel.provider == row.provider,
                    ApiUsageLedgerModel.cache_hit.is_(False),
                    ApiUsageLedgerModel.created_at >= updated_at,
                )
                used_credits, used_usd = session.execute(stmt).one()
                used_c = int(used_credits or 0)
                used_u = round(float(used_usd or 0.0), 6)
                out[row.provider] = {
                    "provider": row.provider,
                    "starting_balance_credits": row.starting_balance_credits,
                    "used_credits_since_set": used_c,
                    "remaining_credits": (
                        max(0, row.starting_balance_credits - used_c)
                        if row.starting_balance_credits is not None
                        else None
                    ),
                    "starting_balance_usd": row.starting_balance_usd,
                    "used_usd_since_set": used_u,
                    "remaining_usd": (
                        round(max(0.0, row.starting_balance_usd - used_u), 6)
                        if row.starting_balance_usd is not None
                        else None
                    ),
                    "updated_at": updated_at.isoformat(),
                    "note": row.note,
                }
        return out


_DEFAULT_STORAGE: Storage | None = None


def get_storage() -> Storage:
    """Return process-wide Storage singleton (uses DATABASE_URL or data/app.db)."""
    global _DEFAULT_STORAGE
    if _DEFAULT_STORAGE is None:
        _DEFAULT_STORAGE = Storage()
    return _DEFAULT_STORAGE
