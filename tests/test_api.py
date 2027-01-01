import ast
import asyncio
import os
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tests._compat import has_module, install_stubs, restore_stubs

_STUB_SNAPSHOT = None


def setUpModule() -> None:
    global _STUB_SNAPSHOT
    missing = [
        m for m in ("fastapi", "pydantic", "sqlalchemy", "dotenv") if not has_module(m)
    ]
    if missing:
        _STUB_SNAPSHOT = install_stubs(*missing)


def tearDownModule() -> None:
    if _STUB_SNAPSHOT is not None:
        restore_stubs(_STUB_SNAPSHOT)


class ApiUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        import fastapi
        import src.api as api_mod

        self.fastapi = fastapi
        self.api_mod = api_mod

    def test_api_layering_and_load_dotenv_before_src_imports(self) -> None:
        api_path = Path(__file__).resolve().parent.parent / "src" / "api.py"
        source = api_path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        imported_modules: list[str] = []
        load_dotenv_line = None
        first_src_import_line = None

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.append(alias.name)
                    if alias.name.startswith("src.") and first_src_import_line is None:
                        first_src_import_line = node.lineno
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                imported_modules.append(mod)
                if mod.startswith("src.") and first_src_import_line is None:
                    first_src_import_line = node.lineno
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "load_dotenv"
                and load_dotenv_line is None
            ):
                load_dotenv_line = node.lineno

        self.assertIsNotNone(load_dotenv_line)
        self.assertIsNotNone(first_src_import_line)
        self.assertLess(load_dotenv_line, first_src_import_line)

        for mod in imported_modules:
            self.assertFalse(mod.startswith("src.bot_commands"), f"Yasaklı import: {mod}")
            self.assertFalse(mod.startswith("src.scraper"), f"Yasaklı import: {mod}")

    def test_lifespan_respects_skip_init_db(self) -> None:
        async def _enter_lifespan() -> None:
            async with self.api_mod.lifespan(self.api_mod.app):
                pass

        with patch.object(self.api_mod, "init_db") as mock_init:
            with patch.dict(os.environ, {"SKIP_INIT_DB": "true"}):
                asyncio.run(_enter_lifespan())
            mock_init.assert_not_called()

            with patch.dict(os.environ, {"SKIP_INIT_DB": "1"}):
                asyncio.run(_enter_lifespan())
            mock_init.assert_not_called()

            with patch.dict(os.environ, {"SKIP_INIT_DB": "false"}):
                asyncio.run(_enter_lifespan())
            mock_init.assert_called_once()

    def test_health_check_ok_and_503_on_db_error(self) -> None:
        db_ok = MagicMock()
        self.assertEqual(self.api_mod.health_check(db=db_ok), {"status": "ok"})
        db_ok.execute.assert_called_once()

        db_bad = MagicMock()
        db_bad.execute.side_effect = RuntimeError("connection refused")
        with self.assertLogs(self.api_mod.logger, level="WARNING"):
            with self.assertRaises(self.fastapi.HTTPException) as ctx:
                self.api_mod.health_check(db=db_bad)
        self.assertEqual(ctx.exception.status_code, 503)

    def test_get_istatistikler_uses_sql_aggregation(self) -> None:
        db = MagicMock()
        db.execute.return_value.all.return_value = [("isci", 10, 7), ("memur", 4, 3)]

        res = self.api_mod.get_istatistikler(db=db)
        self.assertEqual(
            res,
            {
                "toplam": 14,
                "aktif_toplam": 10,
                "isci": {"toplam": 10, "aktif": 7},
                "memur": {"toplam": 4, "aktif": 3},
            },
        )
        db.execute.assert_called_once()

    def test_list_iller_returns_sql_grouped_rows(self) -> None:
        db = MagicMock()
        db.execute.return_value.all.return_value = [("Adana", 5), ("Ankara", 2)]

        res = self.api_mod.list_iller(ilan_turu="memur", aktif_sadece=True, db=db)
        self.assertEqual(len(res), 2)
        self.assertEqual(res[0].il, "Adana")
        self.assertEqual(res[0].ilan_sayisi, 5)
        self.assertEqual(res[1].il, "Ankara")
        self.assertEqual(res[1].ilan_sayisi, 2)

    def test_list_ilanlar_returns_empty_on_non_alnum_city_without_db_query(self) -> None:
        db = MagicMock()
        res = self.api_mod.list_ilanlar(
            il="???", ilan_turu=None, aktif_sadece=True, limit=100, offset=0, db=db
        )
        self.assertEqual(res, [])
        db.execute.assert_not_called()

    def test_get_ilan_404_when_missing_and_path_bounds_configured(self) -> None:
        db = MagicMock()
        db.get.return_value = None
        with self.assertRaises(self.fastapi.HTTPException) as ctx:
            self.api_mod.get_ilan(999, db=db)
        self.assertEqual(ctx.exception.status_code, 404)

        api_path = Path(__file__).resolve().parent.parent / "src" / "api.py"
        tree = ast.parse(api_path.read_text(encoding="utf-8"))
        get_ilan_fn = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "get_ilan"
        )
        ilan_id_default = get_ilan_fn.args.defaults[0]
        self.assertIsInstance(ilan_id_default, ast.Call)
        self.assertEqual(getattr(ilan_id_default.func, "id", None), "Path")
        kw_map = {
            kw.arg: ast.literal_eval(kw.value)
            for kw in ilan_id_default.keywords
            if kw.arg is not None
        }
        self.assertEqual(kw_map.get("ge"), 1)
        self.assertEqual(kw_map.get("le"), 2147483647)

    def test_list_loglar_fail_closed_auth_and_non_ascii_returns_403(self) -> None:
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = ["log1"]

        with patch.dict(os.environ, {"ADMIN_API_KEY": ""}):
            with self.assertRaises(self.fastapi.HTTPException) as ctx:
                self.api_mod.list_loglar(limit=10, x_api_key="anything", db=db)
            self.assertEqual(ctx.exception.status_code, 403)

        with patch.dict(os.environ, {"ADMIN_API_KEY": "super-secret-key"}):
            with self.assertRaises(self.fastapi.HTTPException) as ctx_missing:
                self.api_mod.list_loglar(limit=10, x_api_key=None, db=db)
            self.assertEqual(ctx_missing.exception.status_code, 403)

            with self.assertRaises(self.fastapi.HTTPException) as ctx_wrong:
                self.api_mod.list_loglar(limit=10, x_api_key="wrong", db=db)
            self.assertEqual(ctx_wrong.exception.status_code, 403)

            with self.assertRaises(self.fastapi.HTTPException) as ctx_non_ascii:
                self.api_mod.list_loglar(limit=10, x_api_key="şifre-çğıöşü", db=db)
            self.assertEqual(ctx_non_ascii.exception.status_code, 403)

            rows = self.api_mod.list_loglar(limit=10, x_api_key="super-secret-key", db=db)
            self.assertEqual(rows, ["log1"])

        with patch.dict(os.environ, {"ADMIN_API_KEY": "gizli-anahtar-ş"}):
            rows_utf8 = self.api_mod.list_loglar(limit=10, x_api_key="gizli-anahtar-ş", db=db)
            self.assertEqual(rows_utf8, ["log1"])

    def test_security_headers_middleware(self) -> None:
        async def _call(path: str) -> object:
            req = self.fastapi.Request()
            req.url = SimpleNamespace(path=path)
            resp_obj = SimpleNamespace(headers={})

            async def _next(_req):
                return resp_obj

            return await self.api_mod.add_security_headers(req, _next)

        resp_health = asyncio.run(_call("/health"))
        self.assertEqual(resp_health.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(resp_health.headers["X-Frame-Options"], "DENY")
        self.assertEqual(resp_health.headers["Referrer-Policy"], "strict-origin-when-cross-origin")
        self.assertNotIn("Cache-Control", resp_health.headers)

        resp_loglar = asyncio.run(_call("/loglar"))
        self.assertEqual(resp_loglar.headers["Cache-Control"], "no-store")
        resp_loglar_slash = asyncio.run(_call("/loglar/"))
        self.assertEqual(resp_loglar_slash.headers["Cache-Control"], "no-store")


@unittest.skipUnless(
    has_module("fastapi") and has_module("sqlalchemy") and has_module("pydantic"),
    "FastAPI, SQLAlchemy and Pydantic required for live TestClient integration tests",
)
class ApiIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        from fastapi.testclient import TestClient
        import src.api as api_mod
        import src.database as db_mod

        self.api_mod = api_mod
        self.db_mod = db_mod

        db_mod.configure_database("sqlite:///:memory:")
        db_mod.init_db()

        with db_mod.get_session() as session:
            db_mod.create_ilan(
                session,
                {
                    "ilan_turu": "isci",
                    "il": "İstanbul",
                    "baslik": "Aktif İşçi",
                    "son_basvuru_tarihi": "31.12.2099",
                    "pdf_url": "https://www.iskur.gov.tr/1.pdf",
                    "pdf_url_hash": db_mod.compute_url_hash("https://www.iskur.gov.tr/1.pdf"),
                },
            )
            db_mod.create_ilan(
                session,
                {
                    "ilan_turu": "isci",
                    "il": "Ankara",
                    "baslik": "Süresi Geçmiş İşçi",
                    "son_basvuru_tarihi": "01.01.2020",
                    "pdf_url": "https://www.iskur.gov.tr/2.pdf",
                    "pdf_url_hash": db_mod.compute_url_hash("https://www.iskur.gov.tr/2.pdf"),
                },
            )
            db_mod.create_ilan(
                session,
                {
                    "ilan_turu": "memur",
                    "il": "İstanbul",
                    "baslik": "Aktif Memur",
                    "son_basvuru_tarihi": "31.12.2099",
                    "kpss_bilgisi": "KPSS P3 70",
                    "pdf_url": "https://www.iskur.gov.tr/3.pdf",
                    "pdf_url_hash": db_mod.compute_url_hash("https://www.iskur.gov.tr/3.pdf"),
                },
            )

        self.client = TestClient(api_mod.app)

    def tearDown(self) -> None:
        self.api_mod.app.dependency_overrides.clear()
        self.db_mod.reset_engine()

    def test_routes_and_security_headers(self) -> None:
        r_health = self.client.get("/health")
        self.assertEqual(r_health.status_code, 200)
        self.assertEqual(r_health.json(), {"status": "ok"})
        self.assertEqual(r_health.headers["x-content-type-options"], "nosniff")
        self.assertEqual(r_health.headers["x-frame-options"], "DENY")

        r_stats = self.client.get("/istatistikler")
        self.assertEqual(r_stats.status_code, 200)
        self.assertEqual(
            r_stats.json(),
            {
                "toplam": 3,
                "aktif_toplam": 2,
                "isci": {"toplam": 2, "aktif": 1},
                "memur": {"toplam": 1, "aktif": 1},
            },
        )

        r_iller = self.client.get("/iller", params={"aktif_sadece": "true"})
        self.assertEqual(r_iller.status_code, 200)
        self.assertEqual(r_iller.json(), [{"il": "İstanbul", "ilan_sayisi": 2}])

        r_iller_bad = self.client.get("/iller", params={"ilan_turu": "invalid"})
        self.assertEqual(r_iller_bad.status_code, 422)

        r_ilanlar = self.client.get("/ilanlar", params={"il": "istanbul", "ilan_turu": "memur"})
        self.assertEqual(r_ilanlar.status_code, 200)
        self.assertEqual(len(r_ilanlar.json()), 1)
        self.assertEqual(r_ilanlar.json()[0]["baslik"], "Aktif Memur")

        r_bad_city = self.client.get("/ilanlar", params={"il": "???"})
        self.assertEqual(r_bad_city.status_code, 200)
        self.assertEqual(r_bad_city.json(), [])

        r_404 = self.client.get("/ilanlar/999999")
        self.assertEqual(r_404.status_code, 404)
        self.assertEqual(self.client.get("/ilanlar/0").status_code, 422)
        self.assertEqual(self.client.get("/ilanlar/2147483648").status_code, 422)

        with patch.dict(os.environ, {"ADMIN_API_KEY": "test-secret"}):
            r_unauth = self.client.get("/loglar")
            self.assertEqual(r_unauth.status_code, 403)
            self.assertEqual(r_unauth.headers.get("cache-control"), "no-store")

            r_non_ascii = self.client.get("/loglar", headers={"X-API-Key": "şifre-çğıöşü"})
            self.assertEqual(r_non_ascii.status_code, 403)
            self.assertEqual(r_non_ascii.headers.get("cache-control"), "no-store")

            r_auth = self.client.get("/loglar", headers={"X-API-Key": "test-secret"})
            self.assertEqual(r_auth.status_code, 200)
            self.assertEqual(r_auth.headers.get("cache-control"), "no-store")


if __name__ == "__main__":
    unittest.main()
