import json
from collections.abc import Awaitable, Callable
from email import message_from_bytes
from urllib.parse import parse_qs, quote, unquote, urlsplit

from tests.support.outside_request import OutsideRequest, OutsideResponse

_BUCKETS = "/storage/v1/object/"
_PUBLIC = f"{_BUCKETS}public/"


class FakeSupabase:
    """
    Accepts the calls that delete an account's login, and keeps the files uploaded to storage,
    which it signs links to.

    ::param files { bucket and path: what's stored there }
    ::param signed_for_seconds how long each signed link works, in the order they were signed
    ::param is_down storage refuses every call
    ::param logins_are_stuck it refuses to delete a login
    ::param before_uploaded runs once a file is stored, before the app hears that it is
    """

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.signed_for_seconds: list[int] = []
        self.is_down = False
        self.logins_are_stuck = False
        self.before_uploaded: Callable[[], Awaitable[None]] | None = None

    def opened(self, signed_url: str) -> bytes:
        """What a browser gets from a signed link. It has to be one that was signed."""

        url = urlsplit(signed_url)
        path = unquote(url.path).removeprefix(f"{_BUCKETS}sign/")
        assert parse_qs(url.query)["token"] == [f"signed-{path}"], signed_url
        return self.files[path]

    def file_at(self, url: str) -> bytes:
        """What a browser gets from a file's public URL."""

        return self.files[unquote(urlsplit(url).path).removeprefix(_PUBLIC)]

    def respond(self, request: OutsideRequest) -> OutsideResponse | None:
        if request.method == "DELETE" and request.path.startswith("/auth/v1/admin/users/"):
            if self.logins_are_stuck:
                return OutsideResponse(500, {"code": 500, "msg": "Auth is down"})
            return OutsideResponse(200, {})
        if not request.path.startswith(_BUCKETS):
            return None
        if self.is_down:
            return OutsideResponse(
                503, {"statusCode": "503", "error": "Unavailable", "message": "Storage is down"}
            )
        path = request.path.removeprefix(_BUCKETS)
        if request.method == "POST" and path.startswith("list/"):
            return OutsideResponse(200, self._listed(path.removeprefix("list/"), request))
        if request.method == "POST" and path.startswith("sign/"):
            return self._signed(path.removeprefix("sign/"), request)
        if request.method == "POST":
            self.files[path] = _uploaded_file(request)
            return OutsideResponse(200, {"Key": path, "Id": "file"}, self.before_uploaded)
        if request.method == "DELETE":
            removed = [f"{path}/{name}" for name in json.loads(request.body)["prefixes"]]
            for name in removed:
                self.files.pop(name, None)
            return OutsideResponse(200, [{"name": name} for name in removed])
        return None

    def _signed(self, path: str, request: OutsideRequest) -> OutsideResponse:
        if path not in self.files:
            return OutsideResponse(
                400, {"statusCode": "404", "error": "not_found", "message": "Object not found"}
            )
        self.signed_for_seconds.append(int(json.loads(request.body)["expiresIn"]))
        token = quote(f"signed-{path}", safe="")
        return OutsideResponse(200, {"signedURL": f"/object/sign/{quote(path)}?token={token}"})

    def _listed(self, bucket: str, request: OutsideRequest) -> list[dict[str, str]]:
        folder = f"{bucket}/{json.loads(request.body)['prefix']}/"
        return [
            {"name": path.removeprefix(folder)} for path in self.files if path.startswith(folder)
        ]


def _uploaded_file(request: OutsideRequest) -> bytes:
    form = message_from_bytes(
        b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n" + request.body
    )
    files = [part.get_payload(decode=True) for part in form.walk() if part.get_filename()]
    assert len(files) == 1 and isinstance(files[0], bytes), files
    return files[0]
