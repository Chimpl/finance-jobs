"""Turn the finder's two pages into a small website in site/."""
import shutil
from pathlib import Path

here = Path(__file__).resolve().parent
site = here / "site"
site.mkdir(exist_ok=True)
for name in ("results.html", "careers.html"):
    page = (here / name).read_text(encoding="utf-8")
    # keep search engines out: this is for people who were given the link
    page = page.replace("<head>", '<head>\n<meta name="robots" content="noindex">\n<meta name="viewport" content="width=device-width, initial-scale=1">', 1)
    (site / name).write_text(page, encoding="utf-8")
(site / "index.html").write_text('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Jobs in Canada</title>'
    '<meta name="robots" content="noindex"><meta http-equiv="refresh" content="0; url=results.html"></head>'
    '<body><a href="results.html">Open the job list</a></body></html>', encoding="utf-8")
print("site ready")
