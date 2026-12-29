# PyInstaller spec: freeze `novel-review` into one console exe, desktop/dist/novel-review-server.exe.
# Build from the repo root:
#   .venv/Scripts/python -m PyInstaller desktop/server.spec --noconfirm \
#       --distpath desktop/dist --workpath desktop/build
# It is a console exe on purpose: windowed mode sets sys.stdin/stdout to None, which breaks
# `serve --exit-with-parent`. The desktop shell starts it with CREATE_NO_WINDOW instead.
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).parent
WEB = ROOT / "src" / "novel_review" / "web"

datas = [
    (str(WEB / "templates"), "novel_review/web/templates"),
    (str(WEB / "static"), "novel_review/web/static"),
    # this app's crawlers for lncrawl: copied into lncrawl's data folder, never imported here
    (str(WEB.parent / "lncrawl_sources"), "novel_review/lncrawl_sources"),
]
hiddenimports = collect_submodules("novel_review")
# lncrawl-scraper installs the top-level package `scraper`; it drives curl_cffi.
for pkg in ("uvicorn", "scraper", "curl_cffi"):
    hiddenimports += collect_submodules(pkg)
for pkg in ("langdetect", "scraper", "curl_cffi", "anthropic", "certifi"):
    datas += collect_data_files(pkg)

a = Analysis(
    [str(ROOT / "desktop" / "server_entry.py")],
    pathex=[str(ROOT / "src")],
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["tkinter", "pytest"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    name="novel-review-server",
    console=True,
    upx=False,
)
