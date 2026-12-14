"""Converts Office documents with LibreOffice.

LiteParse can do this too, but it stops only the launcher when a conversion takes too long, and the
real LibreOffice process keeps running. Here every process of a conversion is in one group, and the
whole group is killed.
"""

import contextlib
import os
import signal
import subprocess
from pathlib import Path

from app.ocr.errors import DocumentError, EngineError

# Each conversion gets a new profile, so conversions can run side by side and share nothing.
# It turns off macros, and links to other files and addresses.
_PROFILE = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting">
<prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting">
<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting">
<prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting">
<prop oor:name="DisableActiveContent" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Writer/Content/Update">
<prop oor:name="Link" oor:op="fuse"><value>0</value></prop></item>
<item oor:path="/org.openoffice.Office.Calc/Content/Update">
<prop oor:name="Link" oor:op="fuse"><value>1</value></prop></item>
</oor:items>
"""


# Without one of these, LibreOffice may open a damaged file as plain text and convert its raw bytes.
_INPUT_FILTERS = {
    "doc": "MS Word 97",
    "docx": "MS Word 2007 XML",
    "docm": "MS Word 2007 XML VBA",
    "rtf": "Rich Text Format",
    "odt": "writer8",
    "xls": "MS Excel 97",
    "xlsx": "Calc MS Excel 2007 XML",
    "xlsm": "Calc MS Excel 2007 VBA XML",
    "ods": "calc8",
    "ppt": "MS PowerPoint 97",
    "pptx": "Impress MS PowerPoint 2007 XML",
    "pptm": "Impress MS PowerPoint 2007 XML VBA",
    "odp": "impress8",
}


def convert(source: Path, target_type: str, work_dir: Path, timeout_seconds: float) -> Path:
    """`source` must have its file type as extension. `target_type` is the new one, such as pdf."""
    profile, output = work_dir / "profile", work_dir / "converted"
    (profile / "user").mkdir(parents=True)
    (profile / "user" / "registrymodifications.xcu").write_text(_PROFILE)
    output.mkdir()

    command = [
        # A second limit, which still holds if this process is killed during the conversion.
        "timeout",
        "--signal=KILL",
        str(timeout_seconds + 10),
        "soffice",
        f"-env:UserInstallation={profile.as_uri()}",
        "--headless",
        "--norestore",
        f"--infilter={_INPUT_FILTERS[source.suffix[1:]]}",
        "--convert-to",
        target_type,
        "--outdir",
        str(output),
        str(source),
    ]
    # A clean environment: LibreOffice reads untrusted files, so it must not see our secrets.
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(work_dir),
        "TMPDIR": str(work_dir),
        "LANG": "C.UTF-8",
    }
    try:
        process = subprocess.Popen(  # noqa: S603
            command,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except FileNotFoundError:
        raise EngineError("The conversion could not be started") from None
    try:
        process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        raise DocumentError(
            "CONVERSION_TIMEOUT", "Converting the document took longer than allowed."
        ) from None
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()

    # LibreOffice exits with 0 even when it could not read the file.
    converted = next(output.glob(f"*.{target_type}"), None)
    if converted is None:
        raise DocumentError(
            "CORRUPT_DOCUMENT", "The document could not be opened. It may be damaged."
        )
    return converted
