"""Compatibility helpers and test-scoped module stubs for bare Python environments."""

from __future__ import annotations

import importlib.util
import sys
import types
from contextlib import contextmanager
from typing import Any, Callable, Dict, Generic, Iterator, Optional, TypeVar
from urllib.parse import quote

_T = TypeVar("_T")


def has_module(name: str) -> bool:
    """Return True if a real (non-stub) module/package can be imported."""
    top = name.split(".")[0]
    for key in (top, name):
        mod = sys.modules.get(key)
        if mod is not None and getattr(mod, "_is_compat_stub", False):
            return False
    try:
        return importlib.util.find_spec(name) is not None
    except (ModuleNotFoundError, ValueError):
        return False


def _new_module(name: str, *, is_pkg: bool = False) -> types.ModuleType:
    mod = types.ModuleType(name)
    mod._is_compat_stub = True  # type: ignore[attr-defined]
    if is_pkg:
        mod.__path__ = []  # type: ignore[attr-defined]
    return mod


def _build_httpx_stubs() -> Dict[str, types.ModuleType]:
    mod = _new_module("httpx")

    class Timeout:
        def __init__(self, timeout: Any = None, **kwargs: Any) -> None:
            self.timeout = timeout
            self.kwargs = kwargs

    class Request:
        def __init__(self, method: str = "GET", url: str = "") -> None:
            self.method = method
            self.url = url

    class RequestError(Exception):
        def __init__(self, message: str = "", *, request: Optional[Request] = None) -> None:
            super().__init__(message)
            self.request = request

    class HTTPStatusError(Exception):
        def __init__(
            self,
            message: str = "",
            *,
            request: Optional[Request] = None,
            response: Any = None,
        ) -> None:
            super().__init__(message)
            self.request = request
            self.response = response

    class Response:
        def __init__(
            self,
            status_code: int = 200,
            *,
            content: bytes = b"",
            text: Optional[str] = None,
            json_data: Any = None,
            headers: Optional[dict] = None,
            request: Optional[Request] = None,
        ) -> None:
            self.status_code = status_code
            self.content = content
            self._text = text
            self._json_data = json_data
            self.headers = headers or {}
            self.request = request

        @property
        def text(self) -> str:
            if self._text is not None:
                return self._text
            return self.content.decode("utf-8", errors="replace")

        def json(self) -> Any:
            if self._json_data is not None:
                return self._json_data
            import json

            return json.loads(self.text)

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise HTTPStatusError(
                    f"HTTP {self.status_code}",
                    request=self.request,
                    response=self,
                )

        def iter_bytes(self, chunk_size: int = 8192) -> Iterator[bytes]:
            for idx in range(0, len(self.content), chunk_size):
                yield self.content[idx : idx + chunk_size]

        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    class Client:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.args = args
            self.kwargs = kwargs
            self.headers = dict(kwargs.get("headers") or {})

        def get(self, url: str, **kwargs: Any) -> Response:
            return Response(200)

        def post(self, url: str, **kwargs: Any) -> Response:
            return Response(200)

        def stream(self, method: str, url: str, **kwargs: Any) -> Response:
            return Response(200)

        def close(self) -> None:
            return None

        def __enter__(self) -> "Client":
            return self

        def __exit__(self, *args: Any) -> None:
            self.close()

    mod.Timeout = Timeout  # type: ignore[attr-defined]
    mod.Request = Request  # type: ignore[attr-defined]
    mod.RequestError = RequestError  # type: ignore[attr-defined]
    mod.HTTPStatusError = HTTPStatusError  # type: ignore[attr-defined]
    mod.Response = Response  # type: ignore[attr-defined]
    mod.Client = Client  # type: ignore[attr-defined]
    return {"httpx": mod}


def _build_tenacity_stubs() -> Dict[str, types.ModuleType]:
    mod = _new_module("tenacity")

    def retry(*args: Any, **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            return fn

        return decorator

    mod.retry = retry  # type: ignore[attr-defined]
    mod.retry_if_exception_type = lambda *args, **kwargs: None  # type: ignore[attr-defined]
    mod.stop_after_attempt = lambda *args, **kwargs: None  # type: ignore[attr-defined]
    mod.wait_exponential = lambda *args, **kwargs: None  # type: ignore[attr-defined]
    mod.wait_none = lambda *args, **kwargs: None  # type: ignore[attr-defined]
    return {"tenacity": mod}


def _build_dotenv_stubs() -> Dict[str, types.ModuleType]:
    mod = _new_module("dotenv")
    mod.load_dotenv = lambda *args, **kwargs: False  # type: ignore[attr-defined]
    return {"dotenv": mod}


def _build_apscheduler_stubs() -> Dict[str, types.ModuleType]:
    root = _new_module("apscheduler", is_pkg=True)
    schedulers = _new_module("apscheduler.schedulers", is_pkg=True)
    blocking = _new_module("apscheduler.schedulers.blocking")

    class BlockingScheduler:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.jobs = []

        def add_job(self, func: Any, *args: Any, **kwargs: Any) -> None:
            self.jobs.append((func, args, kwargs))

        def start(self) -> None:
            return None

        def shutdown(self, wait: bool = False) -> None:
            return None

    blocking.BlockingScheduler = BlockingScheduler  # type: ignore[attr-defined]
    root.schedulers = schedulers  # type: ignore[attr-defined]
    schedulers.blocking = blocking  # type: ignore[attr-defined]
    return {
        "apscheduler": root,
        "apscheduler.schedulers": schedulers,
        "apscheduler.schedulers.blocking": blocking,
    }


def _build_bs4_stubs() -> Dict[str, types.ModuleType]:
    mod = _new_module("bs4")

    class BeautifulSoup:
        def __init__(self, markup: Any = "", features: str = "html.parser", **kwargs: Any) -> None:
            self.markup = markup
            self.features = features

        def select(self, selector: str) -> list:
            return []

        def select_one(self, selector: str) -> None:
            return None

        def find(self, *args: Any, **kwargs: Any) -> None:
            return None

        def find_all(self, *args: Any, **kwargs: Any) -> list:
            return []

        def get_text(self, *args: Any, **kwargs: Any) -> str:
            return str(self.markup)

    mod.BeautifulSoup = BeautifulSoup  # type: ignore[attr-defined]
    return {"bs4": mod}


def _build_fitz_stubs() -> Dict[str, types.ModuleType]:
    mod = _new_module("fitz")
    mod.csGRAY = 1  # type: ignore[attr-defined]
    mod.Matrix = lambda *args, **kwargs: None  # type: ignore[attr-defined]
    mod.open = lambda *args, **kwargs: None  # type: ignore[attr-defined]
    return {"fitz": mod}


def _build_pytesseract_stubs() -> Dict[str, types.ModuleType]:
    mod = _new_module("pytesseract")
    mod.image_to_string = lambda *args, **kwargs: ""  # type: ignore[attr-defined]
    return {"pytesseract": mod}


def _build_pil_stubs() -> Dict[str, types.ModuleType]:
    root = _new_module("PIL", is_pkg=True)
    image_mod = _new_module("PIL.Image")
    image_ops_mod = _new_module("PIL.ImageOps")

    image_mod.frombytes = lambda *args, **kwargs: None  # type: ignore[attr-defined]
    image_ops_mod.autocontrast = lambda img, *args, **kwargs: img  # type: ignore[attr-defined]
    root.Image = image_mod  # type: ignore[attr-defined]
    root.ImageOps = image_ops_mod  # type: ignore[attr-defined]
    return {
        "PIL": root,
        "PIL.Image": image_mod,
        "PIL.ImageOps": image_ops_mod,
    }


def _build_fastapi_stubs() -> Dict[str, types.ModuleType]:
    root = _new_module("fastapi", is_pkg=True)
    tc_mod = _new_module("fastapi.testclient")

    class HTTPException(Exception):
        def __init__(self, status_code: int, detail: Any = None, headers: Optional[dict] = None) -> None:
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail
            self.headers = headers

    class Request:
        def __init__(self, headers: Optional[dict] = None) -> None:
            self.headers = headers or {}

    class FastAPI:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.dependency_overrides: Dict[Any, Any] = {}
            self.routes = []

        def middleware(self, _middleware_type: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
            def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
                return fn

            return decorator

        def get(self, path: str, **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
            def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
                self.routes.append(("GET", path, fn))
                return fn

            return decorator

        def post(self, path: str, **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
            def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
                self.routes.append(("POST", path, fn))
                return fn

            return decorator

    class TestClient:
        def __init__(self, app: FastAPI) -> None:
            self.app = app

        def __enter__(self) -> "TestClient":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    root.FastAPI = FastAPI  # type: ignore[attr-defined]
    root.HTTPException = HTTPException  # type: ignore[attr-defined]
    root.Request = Request  # type: ignore[attr-defined]
    root.Depends = lambda dep=None: dep  # type: ignore[attr-defined]
    root.Header = lambda default=None, **kwargs: default  # type: ignore[attr-defined]
    root.Path = lambda default=None, **kwargs: default  # type: ignore[attr-defined]
    root.Query = lambda default=None, **kwargs: default  # type: ignore[attr-defined]
    tc_mod.TestClient = TestClient  # type: ignore[attr-defined]
    root.testclient = tc_mod  # type: ignore[attr-defined]
    return {
        "fastapi": root,
        "fastapi.testclient": tc_mod,
    }


def _build_pydantic_stubs() -> Dict[str, types.ModuleType]:
    mod = _new_module("pydantic")

    def ConfigDict(**kwargs: Any) -> dict:
        return dict(kwargs)

    class BaseModel:
        def __init__(self, **kwargs: Any) -> None:
            for k, v in kwargs.items():
                setattr(self, k, v)

        @classmethod
        def model_validate(cls, obj: Any) -> "BaseModel":
            if isinstance(obj, dict):
                return cls(**obj)
            data = {k: getattr(obj, k) for k in dir(obj) if not k.startswith("_")}
            return cls(**data)

    mod.BaseModel = BaseModel  # type: ignore[attr-defined]
    mod.ConfigDict = ConfigDict  # type: ignore[attr-defined]
    mod.Field = lambda default=None, **kwargs: default  # type: ignore[attr-defined]
    return {"pydantic": mod}


def _build_sqlalchemy_stubs() -> Dict[str, types.ModuleType]:
    root = _new_module("sqlalchemy", is_pkg=True)
    eng_mod = _new_module("sqlalchemy.engine")
    orm_mod = _new_module("sqlalchemy.orm")
    sql_mod = _new_module("sqlalchemy.sql")

    class _Expr:
        def __eq__(self, other: Any) -> "_Expr":  # type: ignore[override]
            return _Expr()

        def __ne__(self, other: Any) -> "_Expr":  # type: ignore[override]
            return _Expr()

        def __ge__(self, other: Any) -> "_Expr":
            return _Expr()

        def __le__(self, other: Any) -> "_Expr":
            return _Expr()

        def __gt__(self, other: Any) -> "_Expr":
            return _Expr()

        def __lt__(self, other: Any) -> "_Expr":
            return _Expr()

        def __or__(self, other: Any) -> "_Expr":
            return _Expr()

        def __and__(self, other: Any) -> "_Expr":
            return _Expr()

        def is_(self, other: Any) -> "_Expr":
            return _Expr()

        def is_not(self, other: Any) -> "_Expr":
            return _Expr()

        def in_(self, other: Any) -> "_Expr":
            return _Expr()

        def like(self, other: Any) -> "_Expr":
            return _Expr()

        def asc(self) -> "_Expr":
            return _Expr()

        def desc(self) -> "_Expr":
            return _Expr()

    class _ColumnStub(_Expr):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.args = args
            self.kwargs = kwargs
            self.default = kwargs.get("default")
            self.name = ""

        def __set_name__(self, owner: Any, name: str) -> None:
            self.name = name

        def __get__(self, instance: Any, owner: Any = None) -> Any:
            if instance is None:
                return self
            if self.name in instance.__dict__:
                return instance.__dict__[self.name]
            if callable(self.default):
                return self.default()
            return self.default

        def __set__(self, instance: Any, value: Any) -> None:
            instance.__dict__[self.name] = value

    class _SelectStub:
        def where(self, *args: Any, **kwargs: Any) -> "_SelectStub":
            return self

        def order_by(self, *args: Any, **kwargs: Any) -> "_SelectStub":
            return self

        def group_by(self, *args: Any, **kwargs: Any) -> "_SelectStub":
            return self

        def limit(self, *args: Any, **kwargs: Any) -> "_SelectStub":
            return self

        def offset(self, *args: Any, **kwargs: Any) -> "_SelectStub":
            return self

    class _TableStub:
        def __init__(self, columns: Optional[Dict[str, Any]] = None) -> None:
            self.c = types.SimpleNamespace(**(columns or {}))
            self.indexes = set()

        def update(self) -> "_UpdateStub":
            return _UpdateStub()

    class _UpdateStub:
        def where(self, *args: Any, **kwargs: Any) -> "_UpdateStub":
            return self

        def values(self, *args: Any, **kwargs: Any) -> "_UpdateStub":
            return self

    class _MetadataStub:
        def create_all(self, bind: Any = None, **kwargs: Any) -> None:
            return None

    class DeclarativeBase:
        metadata = _MetadataStub()

        def __init_subclass__(cls, **kwargs: Any) -> None:
            super().__init_subclass__(**kwargs)
            cols = {
                k: v
                for k, v in cls.__dict__.items()
                if isinstance(v, _ColumnStub)
            }
            cls.__table__ = _TableStub(cols)

        def __init__(self, **kwargs: Any) -> None:
            for k, v in kwargs.items():
                setattr(self, k, v)

    class Mapped(Generic[_T]):
        pass

    class URL:
        def __init__(
            self,
            drivername: str,
            username: Optional[str] = None,
            password: Optional[str] = None,
            host: Optional[str] = None,
            port: Optional[int] = None,
            database: Optional[str] = None,
        ) -> None:
            self.drivername = drivername
            self.username = username
            self.password = password
            self.host = host
            self.port = port
            self.database = database

        @classmethod
        def create(
            cls,
            drivername: str,
            username: Optional[str] = None,
            password: Optional[str] = None,
            host: Optional[str] = None,
            port: Optional[int] = None,
            database: Optional[str] = None,
            query: Optional[dict] = None,
        ) -> "URL":
            return cls(
                drivername=drivername,
                username=username,
                password=password,
                host=host,
                port=port,
                database=database,
            )

        def render_as_string(self, hide_password: bool = True) -> str:
            auth = ""
            if self.username is not None:
                auth = quote(self.username, safe="")
                if self.password is not None:
                    pw = "***" if hide_password else quote(self.password, safe="")
                    auth += f":{pw}"
                auth += "@"
            host_part = self.host or ""
            if self.port is not None:
                host_part += f":{self.port}"
            db_part = f"/{quote(self.database, safe='')}" if self.database else ""
            return f"{self.drivername}://{auth}{host_part}{db_part}"

        def __str__(self) -> str:
            return self.render_as_string(hide_password=True)

    class _DummyConn:
        def execute(self, *args: Any, **kwargs: Any) -> Any:
            return types.SimpleNamespace(
                all=lambda: [],
                first=lambda: None,
                scalars=lambda: types.SimpleNamespace(all=lambda: []),
            )

        def __enter__(self) -> "_DummyConn":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    class Engine:
        def __init__(self, url: Any = "", dialect_name: str = "postgresql") -> None:
            self.url = url
            self.dialect = types.SimpleNamespace(name=dialect_name)

        def begin(self) -> _DummyConn:
            return _DummyConn()

        def dispose(self) -> None:
            return None

    class Session:
        def add(self, obj: Any) -> None:
            return None

        def flush(self) -> None:
            return None

        def commit(self) -> None:
            return None

        def rollback(self) -> None:
            return None

        def close(self) -> None:
            return None

        def get(self, model: Any, ident: Any) -> Any:
            return None

        def execute(self, stmt: Any) -> Any:
            return types.SimpleNamespace(
                all=lambda: [],
                first=lambda: None,
                scalar=lambda: None,
                scalar_one=lambda: None,
                scalars=lambda: types.SimpleNamespace(all=lambda: []),
                scalar_one_or_none=lambda: None,
            )

    def sessionmaker(*args: Any, **kwargs: Any) -> Callable[[], Session]:
        def factory() -> Session:
            return Session()

        return factory

    class _EventModule:
        @staticmethod
        def listens_for(target: Any, identifier: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
            def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
                return fn

            return decorator

    class _FuncProxy:
        def __getattr__(self, _name: str) -> Callable[..., _Expr]:
            return lambda *args, **kwargs: _Expr()

    def _type_factory(*args: Any, **kwargs: Any) -> Any:
        return None

    root.Boolean = _type_factory  # type: ignore[attr-defined]
    root.Date = _type_factory  # type: ignore[attr-defined]
    root.DateTime = _type_factory  # type: ignore[attr-defined]
    root.Index = lambda *args, **kwargs: None  # type: ignore[attr-defined]
    root.Integer = _type_factory  # type: ignore[attr-defined]
    root.String = _type_factory  # type: ignore[attr-defined]
    root.Text = _type_factory  # type: ignore[attr-defined]
    root.create_engine = lambda url, **kwargs: Engine(url=url)  # type: ignore[attr-defined]
    root.event = _EventModule  # type: ignore[attr-defined]
    root.inspect = lambda obj: types.SimpleNamespace(attrs=types.SimpleNamespace())  # type: ignore[attr-defined]
    root.select = lambda *args, **kwargs: _SelectStub()  # type: ignore[attr-defined]
    root.text = lambda sql: sql  # type: ignore[attr-defined]
    root.func = _FuncProxy()  # type: ignore[attr-defined]
    root.case = lambda *args, **kwargs: _Expr()  # type: ignore[attr-defined]
    root.or_ = lambda *args: _Expr()  # type: ignore[attr-defined]
    root.and_ = lambda *args: _Expr()  # type: ignore[attr-defined]

    eng_mod.Engine = Engine  # type: ignore[attr-defined]
    eng_mod.URL = URL  # type: ignore[attr-defined]

    orm_mod.DeclarativeBase = DeclarativeBase  # type: ignore[attr-defined]
    orm_mod.Mapped = Mapped  # type: ignore[attr-defined]
    orm_mod.Session = Session  # type: ignore[attr-defined]
    orm_mod.mapped_column = lambda *args, **kwargs: _ColumnStub(*args, **kwargs)  # type: ignore[attr-defined]
    orm_mod.sessionmaker = sessionmaker  # type: ignore[attr-defined]

    root.engine = eng_mod  # type: ignore[attr-defined]
    root.orm = orm_mod  # type: ignore[attr-defined]
    root.sql = sql_mod  # type: ignore[attr-defined]

    return {
        "sqlalchemy": root,
        "sqlalchemy.engine": eng_mod,
        "sqlalchemy.orm": orm_mod,
        "sqlalchemy.sql": sql_mod,
    }


_STUB_BUILDERS: Dict[str, Callable[[], Dict[str, types.ModuleType]]] = {
    "httpx": _build_httpx_stubs,
    "tenacity": _build_tenacity_stubs,
    "dotenv": _build_dotenv_stubs,
    "apscheduler": _build_apscheduler_stubs,
    "bs4": _build_bs4_stubs,
    "fitz": _build_fitz_stubs,
    "pytesseract": _build_pytesseract_stubs,
    "PIL": _build_pil_stubs,
    "fastapi": _build_fastapi_stubs,
    "pydantic": _build_pydantic_stubs,
    "sqlalchemy": _build_sqlalchemy_stubs,
}

_SENTINEL = object()


def install_stubs(*packages: str) -> Dict[str, Any]:
    """
    Install test-scoped stubs into sys.modules for any requested packages that
    are not genuinely installed. Returns a snapshot for restore_stubs().
    """
    targets = packages if packages else tuple(_STUB_BUILDERS.keys())
    snapshot: Dict[str, Any] = {}
    for pkg in targets:
        if has_module(pkg):
            continue
        builder = _STUB_BUILDERS.get(pkg)
        if builder is None:
            continue
        for mod_name, mod_obj in builder().items():
            if mod_name not in snapshot:
                snapshot[mod_name] = sys.modules.get(mod_name, _SENTINEL)
            sys.modules[mod_name] = mod_obj
    return snapshot


def restore_stubs(snapshot: Dict[str, Any]) -> None:
    """Restore sys.modules entries modified by install_stubs()."""
    for mod_name, prev in snapshot.items():
        if prev is _SENTINEL:
            sys.modules.pop(mod_name, None)
        else:
            sys.modules[mod_name] = prev


@contextmanager
def stubbed_modules(*packages: str) -> Iterator[None]:
    """Context manager that installs missing stubs and restores sys.modules on exit."""
    snapshot = install_stubs(*packages)
    try:
        yield
    finally:
        restore_stubs(snapshot)
