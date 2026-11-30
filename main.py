import asyncio
import json
import logging
import os
import secrets
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from typing import Annotated, Optional
from urllib.parse import unquote

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
DEMO_ONLY = os.getenv("AUDIT_DEMO_ONLY") == "1"
if not DEMO_ONLY and os.getenv("AUDIT_LOAD_DOTENV", "1") != "0":
    load_dotenv(BASE_DIR / ".env")

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile  # noqa: E402
from fastapi.concurrency import run_in_threadpool  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from pydantic import Field, TypeAdapter, ValidationError  # noqa: E402
from starlette.datastructures import Headers  # noqa: E402

from analyzer import (  # noqa: E402
    _get_client,
    audit_events,
    build_rules_report,
    describe_llm_error,
    get_active_agents,
    get_settings,
    is_llm_configured,
    request_model_json,
    run_full_fintech_audit,
)
from audit_profile import DataFileError  # noqa: E402
from audit_compare import ComparisonRequest, compare_reports  # noqa: E402
from audit_documents import DocumentBundle, DocumentSource, MAX_DOCUMENTS, PreparedDocument, safe_file_name  # noqa: E402
from audit_questions import QuestionRequest, answer_question, report_findings  # noqa: E402
from evaluation import CASES_PATH, REPLAY_PATH, load_replay, load_suite, replay_report, validate_replay  # noqa: E402
from languages import Language, error_text  # noqa: E402
from parser import DocumentLimitError, ParseError, normalize_text, parse_document  # noqa: E402
from review_insights import insight_criteria  # noqa: E402
from schemas import CheckMode, DOCUMENT_ROLES, DocumentRole  # noqa: E402

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("auditor.api")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("openai").setLevel(logging.WARNING)

STATIC_DIR = BASE_DIR / "static"
TEMPLATE_DIR = BASE_DIR / "templates"


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, default)))
    except ValueError:
        return default


DEMO_PASSWORD = "" if DEMO_ONLY else os.getenv("DEMO_PASSWORD", "")
MAX_SPEC_CHARS = _int_env("MAX_SPEC_CHARS", 60000)
MIN_SPEC_CHARS = _int_env("MIN_SPEC_CHARS", 40)
MAX_CONTEXT_CHARS = _int_env("MAX_CONTEXT_CHARS", 5000)
MAX_UPLOAD_MB = _int_env("MAX_UPLOAD_MB", 10)
MAX_BODY_BYTES = MAX_DOCUMENTS * MAX_UPLOAD_MB * 1024 * 1024 + 4 * (MAX_SPEC_CHARS + MAX_CONTEXT_CHARS) + 65536
AUDIT_PATHS = {"/api/audit", "/api/audit/stream", "/api/audit/rules", "/api/audit/ask", "/api/audit/compare", "/api/document/inspect"}
NO_STORE = {"Cache-Control": "no-store"}
PACKAGE_INPUT = TypeAdapter(Annotated[list[PreparedDocument], Field(min_length=1, max_length=MAX_DOCUMENTS)])


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.settings = get_settings(live=not DEMO_ONLY)
    app.state.llm_slots = asyncio.Semaphore(app.state.settings.max_parallel)
    app.state.demo = {}
    try:
        suite_path = BASE_DIR / (os.getenv("AUDIT_DEMO_DATASET") or CASES_PATH)
        replay_path = BASE_DIR / (os.getenv("AUDIT_DEMO_REPLAY") or REPLAY_PATH)
        suite, replay = load_suite(suite_path), load_replay(replay_path)
        if suite.demo:
            validate_replay(replay, suite, app.state.settings)
            cases = {case.id: case for case in suite.cases}
            app.state.demo = {
                language: (cases[pair.before], cases[pair.after], replay)
                for language, pair in suite.demo.items()
            }
    except DataFileError as exc:
        logger.info("Пример до и после недоступен (%s)", exc)
    yield


def _check_auth(x_demo_password: Optional[str]) -> None:
    if not DEMO_PASSWORD:
        return
    # Клиент передает пароль через encodeURIComponent, чтобы работала кириллица в заголовке.
    supplied = unquote(x_demo_password or "")
    if not secrets.compare_digest(supplied.encode("utf-8"), DEMO_PASSWORD.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Неверный пароль доступа")


class GuardAuditRequests:
    """Проверяет пароль и байтовый лимит до разбора формы FastAPI."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope["method"] != "POST"
                or scope["path"].rstrip("/") not in AUDIT_PATHS):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        header_language = headers.get("accept-language", "").split(",", 1)[0].split("-", 1)[0].lower()
        language = header_language if header_language in ("kk", "en") else "ru"
        try:
            _check_auth(headers.get("x-demo-password"))
            size = headers.get("content-length")
            if size is not None and (not size.isdecimal() or len(size) > 20):
                raise HTTPException(400, error_text(language, "body_size"))
            if size is not None and int(size) > MAX_BODY_BYTES:
                raise HTTPException(413, error_text(language, "body_limit"))
        except HTTPException as exc:
            await JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=NO_STORE)(scope, receive, send)
            return

        consumed = 0

        async def receive_limited():
            nonlocal consumed
            message = await receive()
            if message["type"] == "http.request":
                consumed += len(message.get("body", b""))
                if consumed > MAX_BODY_BYTES:
                    raise HTTPException(413, error_text(language, "body_limit"))
            return message

        await self.app(scope, receive_limited, send)


app = FastAPI(title="REQUIRAGENTS API", lifespan=lifespan)
app.add_middleware(GuardAuditRequests)

cors_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()]
if cors_origins:
    app.add_middleware(CORSMiddleware, allow_origins=cors_origins, allow_methods=["*"], allow_headers=["*"])


async def _parse_upload(file: UploadFile, role: DocumentRole, language: Language, *, named_errors: bool) -> DocumentSource:
    name = safe_file_name(file.filename or "")
    limit = MAX_UPLOAD_MB * 1024 * 1024
    prefix = f"{name} · " if named_errors else ""
    try:
        raw = await file.read(limit + 1)
        if len(raw) > limit:
            raise HTTPException(413, prefix + error_text(language, "upload_limit", limit=MAX_UPLOAD_MB))
        parsed = await run_in_threadpool(parse_document, name, raw, max_chars=MAX_SPEC_CHARS, language=language)
        return DocumentSource(parsed.text, name, role, parsed.warnings)
    except HTTPException:
        raise
    except DocumentLimitError as exc:
        raise HTTPException(413, prefix + str(exc)) from None
    except ParseError as exc:
        raise HTTPException(400, prefix + str(exc)) from None
    except Exception as exc:
        logger.warning("Ошибка разбора документа (%s)", type(exc).__name__)
        raise HTTPException(400, prefix + error_text(language, "file_unreadable")) from None
    finally:
        await file.close()


async def _prepare_input(text: Optional[str], extra_context: Optional[str],
                         file: Optional[UploadFile], language: Language, *,
                         files: list[UploadFile] | None = None, roles: list[DocumentRole] | None = None,
                         package: str | None = None) -> tuple[DocumentBundle, str]:
    if (files and file) or (package and (files or file or (text or "").strip())):
        raise HTTPException(400, error_text(language, "document_selection"))
    uploads = files or ([file] if file and file.filename else [])
    if len(uploads) > MAX_DOCUMENTS:
        raise HTTPException(400, error_text(language, "document_count", limit=MAX_DOCUMENTS))
    if roles is not None and len(roles) != len(uploads):
        raise HTTPException(400, error_text(language, "document_roles"))

    if package:
        try:
            saved = PACKAGE_INPUT.validate_json(package)
        except ValidationError:
            raise HTTPException(400, error_text(language, "invalid_package")) from None
        sources = [DocumentSource(normalize_text(item.text), item.name, item.role) for item in saved]
    elif uploads:
        assignment = roles if roles is not None else ["main", *(["appendix"] * (len(uploads) - 1))]
        sources = []
        size = 0
        for upload, role in zip(uploads, assignment, strict=True):
            source = await _parse_upload(upload, role, language, named_errors=len(uploads) > 1)
            size += len(source.text) + (2 if sources else 0)
            if size > MAX_SPEC_CHARS:
                raise HTTPException(413, error_text(language, "text_limit", limit=MAX_SPEC_CHARS))
            sources.append(source)
    else:
        sources = [DocumentSource(normalize_text(text or ""))]
    if not any(source.text for source in sources):
        raise HTTPException(400, error_text(language, "missing_input"))
    if any(not source.text for source in sources):
        raise HTTPException(400, error_text(language, "invalid_package"))
    bundle = DocumentBundle(sources)
    spec_text = bundle.text
    if not spec_text:
        raise HTTPException(400, error_text(language, "missing_input"))
    if len(spec_text) < MIN_SPEC_CHARS:
        raise HTTPException(400, error_text(language, "short_text", limit=MIN_SPEC_CHARS))
    if len(spec_text) > MAX_SPEC_CHARS:
        raise HTTPException(413, error_text(language, "text_limit", limit=MAX_SPEC_CHARS))

    context = (extra_context or "").strip()
    if len(context) > MAX_CONTEXT_CHARS:
        raise HTTPException(413, error_text(language, "context_limit", limit=MAX_CONTEXT_CHARS))
    return bundle, context


@app.get("/api/health")
async def health():
    return {"status": "ok"}


@app.get("/api/config")
async def get_config(request: Request, language: Language = "ru"):
    settings = request.app.state.settings
    return {
        "auth_required": bool(DEMO_PASSWORD),
        "api_key_configured": is_llm_configured(settings),
        "model": settings.model,
        "provider": settings.provider,
        "structured_mode": settings.structured_mode,
        "agents": get_active_agents(settings, language),
        "check_modes": {
            mode: {
                "criteria": len({
                    rule for rule, criterion in settings.profile.check_criteria(mode).items()
                    if set(settings.enabled_agents).intersection(criterion.agents)
                }),
                "agents": get_active_agents(settings, language, mode),
            }
            for mode in ("quick", "deep")
        },
        "rule_modes": {mode: len(insight_criteria(settings.profile, mode)) for mode in ("quick", "deep")},
        "document_roles": list(DOCUMENT_ROLES),
        "profile": settings.profile.identity(language),
        "examples": [example.model_dump() for example in settings.profile.localized_examples(language)],
        "demo_available": language in request.app.state.demo,
        "limits": {
            "min_spec_chars": MIN_SPEC_CHARS,
            "max_spec_chars": MAX_SPEC_CHARS,
            "max_context_chars": MAX_CONTEXT_CHARS,
            "max_upload_mb": MAX_UPLOAD_MB,
            "max_files": MAX_DOCUMENTS,
            "max_defects_per_agent": settings.max_defects,
        },
    }


@app.post("/api/auth")
async def verify_auth(x_demo_password: Optional[str] = Header(default="")):
    _check_auth(x_demo_password)
    return {"status": "ok"}


@app.post("/api/audit")
async def audit_spec(
    request: Request,
    text: Optional[str] = Form(default=""),
    extra_context: Optional[str] = Form(default=""),
    language: Language = Form(default="ru"),
    file: Optional[UploadFile] = File(default=None),
    files: list[UploadFile] | None = File(default=None),
    roles: list[DocumentRole] | None = Form(default=None),
    mode: CheckMode = Form(default="deep"),
    package: str | None = Form(default=None),
    x_demo_password: Optional[str] = Header(default=""),
):
    """Аудит одним ответом (удобно для curl/скриптов)."""
    _check_auth(x_demo_password)
    bundle, context = await _prepare_input(text, extra_context, file, language, files=files, roles=roles, package=package)
    settings = request.app.state.settings

    try:
        result = await run_full_fintech_audit(
            bundle.text, context, settings=settings, semaphore=request.app.state.llm_slots,
            source_warnings=bundle.warnings, language=language, bundle=bundle, check_mode=mode,
        )
    except Exception as exc:
        status, message = describe_llm_error(exc, settings, language)
        raise HTTPException(status_code=status, detail=message) from None

    if not result["coverage"]["agents_completed"]:
        first = result["modules"][0]
        raise HTTPException(status_code=first["status_code"], detail=first["error"] or "Проверка не завершилась.")
    return JSONResponse(result, headers=NO_STORE)


@app.post("/api/audit/stream")
async def audit_spec_stream(
    request: Request,
    text: Optional[str] = Form(default=""),
    extra_context: Optional[str] = Form(default=""),
    language: Language = Form(default="ru"),
    file: Optional[UploadFile] = File(default=None),
    files: list[UploadFile] | None = File(default=None),
    roles: list[DocumentRole] | None = Form(default=None),
    mode: CheckMode = Form(default="deep"),
    package: str | None = Form(default=None),
    x_demo_password: Optional[str] = Header(default=""),
):
    """Аудит с прогрессом и кратким описанием извлечённого документа."""
    _check_auth(x_demo_password)
    bundle, context = await _prepare_input(text, extra_context, file, language, files=files, roles=roles, package=package)

    settings = request.app.state.settings
    if not is_llm_configured(settings):
        # Проверяем до начала стрима, чтобы фронтенд получил обычную HTTP-ошибку.
        raise HTTPException(status_code=503, detail=error_text(language, "model_unavailable"))

    async def event_stream():
        try:
            source = _document_summary(bundle)
            yield json.dumps({"type": "document_ready", "source": source}, ensure_ascii=False) + "\n"
            events = audit_events(
                bundle.text, context, settings=settings, semaphore=request.app.state.llm_slots,
                source_warnings=bundle.warnings, language=language, bundle=bundle, check_mode=mode,
            )
            async with aclosing(events):
                async for event in events:
                    yield json.dumps(event, ensure_ascii=False) + "\n"
        except Exception as exc:
            logger.warning("Сбой во время проверки (%s)", type(exc).__name__)
            status, message = describe_llm_error(exc, settings, language)
            yield json.dumps({"type": "error", "status": status, "detail": message}, ensure_ascii=False) + "\n"

    return StreamingResponse(
        event_stream(),
        media_type="application/x-ndjson",
        headers={**NO_STORE, "X-Accel-Buffering": "no"},
    )


def _document_summary(bundle: DocumentBundle) -> dict:
    requirements = bundle.requirements()
    sections = list(dict.fromkeys(item["section"] for item in requirements if item["section"]))
    return {
        "format": bundle.manifest[0]["format"] if len(bundle.sources) == 1 else "PACKAGE",
        "requirements": len(requirements), "section_count": len(sections), "sections": sections[:6],
        "warnings": bundle.warnings,
        **({"files": bundle.manifest} if len(bundle.sources) > 1 else {}),
    }


@app.post("/api/document/inspect")
async def inspect_document(
    text: Optional[str] = Form(default=""),
    language: Language = Form(default="ru"),
    file: Optional[UploadFile] = File(default=None),
    files: list[UploadFile] | None = File(default=None),
    roles: list[DocumentRole] | None = Form(default=None),
    package: str | None = Form(default=None),
    x_demo_password: Optional[str] = Header(default=""),
):
    _check_auth(x_demo_password)
    bundle, _ = await _prepare_input(text, "", file, language, files=files, roles=roles, package=package)
    return JSONResponse(_document_summary(bundle), headers=NO_STORE)


@app.post("/api/audit/compare")
async def compare_audits(comparison: ComparisonRequest, x_demo_password: Optional[str] = Header(default="")):
    _check_auth(x_demo_password)
    if sum(len(item.text) for item in comparison.after_sources) > MAX_SPEC_CHARS:
        raise HTTPException(413, error_text("ru", "text_limit", limit=MAX_SPEC_CHARS))
    return JSONResponse(
        compare_reports(comparison.before, comparison.after, comparison.after_sources), headers=NO_STORE,
    )


@app.post("/api/audit/rules")
async def audit_rules(
    request: Request,
    text: Optional[str] = Form(default=""),
    language: Language = Form(default="ru"),
    mode: CheckMode = Form(default="deep"),
    file: Optional[UploadFile] = File(default=None),
    files: list[UploadFile] | None = File(default=None),
    roles: list[DocumentRole] | None = Form(default=None),
    package: str | None = Form(default=None),
    x_demo_password: Optional[str] = Header(default=""),
):
    _check_auth(x_demo_password)
    bundle, _ = await _prepare_input(text, "", file, language, files=files, roles=roles, package=package)
    result = await run_in_threadpool(build_rules_report, bundle, request.app.state.settings, language, mode)
    return JSONResponse(result, headers=NO_STORE)


@app.get("/api/demo")
async def demo(request: Request, language: Language = "ru", mode: CheckMode = "deep",
               x_demo_password: Optional[str] = Header(default="")):
    _check_auth(x_demo_password)
    data = request.app.state.demo.get(language)
    if not data:
        raise HTTPException(404, "Для этого профиля пока нет примера до и после.")
    before, after, replay = data
    settings = request.app.state.settings
    results = [
        {
            "title": case.title,
            "text": case.text,
            "context": case.context,
            "report": replay_report(case, replay, settings, check_mode=mode),
        }
        for case in (before, after)
    ]
    return JSONResponse({"before": results[0], "after": results[1]}, headers=NO_STORE)


@app.post("/api/audit/ask")
async def ask_document(
    request: Request, question: QuestionRequest, x_demo_password: Optional[str] = Header(default=""),
):
    _check_auth(x_demo_password)
    settings = request.app.state.settings
    if question.demo_version:
        demo_data = request.app.state.demo.get(question.language)
        if not demo_data:
            raise HTTPException(404, error_text(question.language, "model_unavailable"))
        before, after, replay = demo_data
        case = before if question.demo_version == "before" else after
        demo_report = replay_report(case, replay, settings, check_mode=question.mode)
        result = await answer_question(question, demo_report["document"]["text"], report_findings(demo_report))
        return JSONResponse(result, headers=NO_STORE)

    bundle = None
    if question.documents:
        sources = [DocumentSource(normalize_text(item.text), item.name, item.role) for item in question.documents]
        if any(not item.text for item in sources):
            raise HTTPException(400, error_text(question.language, "invalid_package"))
        bundle = DocumentBundle(sources)
    document = bundle.text if bundle else normalize_text(question.document)
    if len(document) > MAX_SPEC_CHARS:
        raise HTTPException(413, error_text(question.language, "text_limit", limit=MAX_SPEC_CHARS))

    async def select(system, payload):
        async with request.app.state.llm_slots, _get_client(settings) as client:
            return await asyncio.wait_for(request_model_json(client, settings, system, payload), timeout=20)

    live_selection = select if is_llm_configured(settings) else None
    result = await answer_question(question, document, question.findings, live_selection, bundle=bundle)
    return JSONResponse(result, headers=NO_STORE)


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def _site_page(page: str, title: str) -> HTMLResponse:
    layout = (TEMPLATE_DIR / "layout.html").read_text(encoding="utf-8")
    content = (TEMPLATE_DIR / f"{page}.html").read_text(encoding="utf-8")
    html = (
        layout.replace("{{ title }}", title)
        .replace("{{ page }}", page)
        .replace("<!-- PAGE CONTENT -->", content)
    )
    return HTMLResponse(
        html,
        headers={
            "Cache-Control": "no-cache",
            "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/", response_class=HTMLResponse)
def index():
    return _site_page("home", "REQUIRAGENTS · проверка ТЗ до разработки")


@app.get("/audit", response_class=HTMLResponse)
def audit_page():
    return _site_page("audit", "Проверка ТЗ · REQUIRAGENTS")


@app.get("/how", response_class=HTMLResponse)
def how_page():
    return _site_page("how", "Как это работает · REQUIRAGENTS")
