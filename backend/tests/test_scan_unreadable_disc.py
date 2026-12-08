"""A disc the drive can't read must not be reported as "no disc inserted".

Captured from the ripper host with a damaged disc in the drive: MakeMKV sees
the disc (DRV state 2) but every read fails with an L-EC medium error, so it
finds no titles.
"""

import asyncio
import sys

import pytest

from services import makemkv_service

REAL_EXEC = asyncio.create_subprocess_exec

MEDIUM_ERROR_OUTPUT = "\n".join(
    [
        'MSG:1005,0,1,"MakeMKV v2.0.0 linux(x64-release) started","%1 started","MakeMKV v2.0.0 linux(x64-release)"',
        *[
            'MSG:2003,0,3,"Error \'Scsi error - MEDIUM ERROR:L-EC UNCORRECTABLE ERROR\' occurred while reading '
            '\'BD-RE HL-DT-ST BD-RE  WH14NS40 1.05 KLLK6IH0607\' at offset \'0\'","%1","x"'
        ]
        * 5,
        'DRV:0,2,999,0,"BD-RE HL-DT-ST BD-RE  WH14NS40 1.05 KLLK6IH0607","","/dev/sr0"',
        'DRV:1,256,999,0,"","",""',
    ]
)

EMPTY_DRIVE_OUTPUT = "\n".join(
    [
        'MSG:1005,0,1,"MakeMKV v2.0.0 linux(x64-release) started","%1 started","MakeMKV v2.0.0 linux(x64-release)"',
        'DRV:0,0,999,0,"BD-RE HL-DT-ST BD-RE  WH14NS40 1.05 KLLK6IH0607","","/dev/sr0"',
    ]
)


def _makemkvcon_printing(output: str):
    async def _exec(*_args, **kwargs):
        return await REAL_EXEC(sys.executable, "-c", f"print({output!r})", **kwargs)

    return _exec


@pytest.fixture
def makemkvcon(monkeypatch):
    monkeypatch.setattr(makemkv_service, "makemkvcon_available", lambda: True)

    def _use(output: str):
        monkeypatch.setattr(makemkv_service.asyncio, "create_subprocess_exec", _makemkvcon_printing(output))

    return _use


async def test_a_medium_error_says_the_disc_is_unreadable(makemkvcon):
    makemkvcon(MEDIUM_ERROR_OUTPUT)

    result = await makemkv_service.scan_disc()

    assert result["titles"] == []
    assert result["error"] == makemkv_service.UNREADABLE_DISC_MESSAGE
    assert "is a disc inserted" not in result["error"]


async def test_an_empty_drive_still_asks_for_a_disc(makemkvcon):
    makemkvcon(EMPTY_DRIVE_OUTPUT)

    result = await makemkv_service.scan_disc()

    assert result["titles"] == []
    assert result["error"].startswith("No titles found — is a disc inserted?")
