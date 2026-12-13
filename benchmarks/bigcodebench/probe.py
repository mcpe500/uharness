"""Read only Python distribution metadata, never benchmark code or cached data."""
import importlib.metadata as metadata
import platform
import sys

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

# Public dependency names from Requirements/requirements-eval.txt at 09dd993f.
ROOTS = """
beautifulsoup4 blake3 chardet cryptography datetime Django dnspython docxtpl Faker
flask_login flask_restful flask_wtf Flask-Mail flask folium gensim geopandas geopy
holidays keras Levenshtein librosa lxml matplotlib mechanize natsort networkx nltk
numba numpy opencv-python-headless openpyxl pandas Pillow prettytable psutil
pycryptodome pyfakefs pyquery pytesseract pytest python_http_client python-dateutil
python-docx python-Levenshtein-wheels pytz PyYAML requests_mock requests rsa
scikit-image scikit-learn scipy seaborn selenium sendgrid shapely soundfile
statsmodels sympy tensorflow textblob texttable Werkzeug wikipedia wordcloud
wordninja WTForms xlrd xlwt xmltodict pyarrow packaging
"""


def lock() -> str:
    pending = ROOTS.split()
    pins = {}
    while pending:
        name = canonicalize_name(pending.pop())
        if name in pins:
            continue
        if name in {"bigcodebench", "datasets"}:
            raise RuntimeError("unexpected benchmark dependency")
        package = metadata.distribution(name)
        pins[name] = package.version
        for spec in package.requires or ():
            dep = Requirement(spec)
            if not dep.marker or dep.marker.evaluate({"extra": ""}):
                pending.append(dep.name)
    return "\n".join(f"{name}=={pins[name]}" for name in sorted(pins))


if __name__ == "__main__":
    print(f"# Python {platform.python_version()} {platform.machine()}")
    if "--python" not in sys.argv:
        print(lock())
