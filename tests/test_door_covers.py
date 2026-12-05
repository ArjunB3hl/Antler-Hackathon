"""Cover images: PUT /api/orgs/{orgId}/events/{eventId}/cover and GET /api/events/{eventId}/cover.

Run against the door stack (APP_BASE_URL is required, see tests/door_helpers.py):
    APP_BASE_URL=http://127.0.0.1:18086 GATEHOUSE_PSQL='...' .venv/bin/python -m pytest -q tests/test_door_covers.py

Tests named `test_db_assisted_*` need GATEHOUSE_PSQL (staff membership, cancelled event).
"""

from __future__ import annotations

import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import pytest

from tests.door_helpers import (
    User,
    add_ticket_type,
    assert_error_body,
    cancel_in_db,  # noqa: F401  (fixture)
    create_event,
    create_org,
    db_sql,  # noqa: F401  (fixture)
    file_part,
    get,
    jpeg_bytes,
    make_staff,  # noqa: F401  (fixture)
    multipart_body,
    png_bytes,
    publish,
    register,
    send_multipart,
    send_raw,
)
from tests.http_harness import Request

MAX = 5_242_880


@dataclass(frozen=True)
class Ev:
    owner: User
    org_id: str
    event_id: str

    @property
    def put_path(self) -> str:
        return f"/api/orgs/{self.org_id}/events/{self.event_id}/cover"

    @property
    def get_path(self) -> str:
        return f"/api/events/{self.event_id}/cover"


def _event(api, published: bool) -> Ev:
    owner = register(api)
    org = create_org(api, owner)
    event = create_event(api, owner, org["id"])
    if published:
        add_ticket_type(api, owner, org["id"], event["id"])
        publish(api, owner, org["id"], event["id"])
    return Ev(owner, org["id"], event["id"])


@pytest.fixture
def draft(local_api) -> Ev:
    return _event(local_api, published=False)


@pytest.fixture
def live(local_api) -> Ev:
    return _event(local_api, published=True)


def upload(ev: Ev, data: bytes, user: User | None = None, **part):
    return send_multipart(ev.put_path, [file_part(data, **part)], user or ev.owner, method="PUT")


# --- happy path ---------------------------------------------------------------------------


def test_png_upload_returns_cover_url_and_serves_bytes(local_api, live):
    data = png_bytes(1024)
    reply = upload(live, data)
    assert reply.status == 200
    assert reply.json() == {"cover_url": f"/api/events/{live.event_id}/cover"}

    served = get(live.get_path)
    assert served.status == 200
    assert served.body == data
    assert served.headers["content-type"] == "image/png"
    assert served.headers["x-content-type-options"] == "nosniff"
    assert served.headers["content-disposition"] == "inline"
    assert served.headers["content-security-policy"] == "default-src 'none'; sandbox; frame-ancestors 'none'"


def test_jpeg_upload_is_served_as_jpeg(live):
    data = jpeg_bytes(2048)
    assert upload(live, data, filename="photo.jpg", content_type="image/jpeg").status == 200
    served = get(live.get_path)
    assert served.status == 200
    assert served.headers["content-type"] == "image/jpeg"
    assert served.body == data


def test_new_upload_replaces_old_and_type_follows_content(live):
    assert upload(live, png_bytes(300)).status == 200
    second = jpeg_bytes(400)
    assert upload(live, second).status == 200
    served = get(live.get_path)
    assert served.headers["content-type"] == "image/jpeg"
    assert served.body == second


def test_event_objects_carry_cover_url(local_api, live):
    detail = local_api.send(Request("GET", f"/api/events/{live.event_id}"))
    assert detail.json()["event"]["cover_url"] is None
    assert upload(live, png_bytes()).status == 200
    detail = local_api.send(Request("GET", f"/api/events/{live.event_id}"))
    assert detail.json()["event"]["cover_url"] == f"/api/events/{live.event_id}/cover"


def test_cover_on_a_draft_is_stored_but_public_read_is_404_until_published(local_api, draft):
    data = png_bytes(500)
    assert upload(draft, data).status == 200
    assert_error_body(*_sb(get(draft.get_path)), 404, "not_found")
    add_ticket_type(local_api, draft.owner, draft.org_id, draft.event_id)
    event = publish(local_api, draft.owner, draft.org_id, draft.event_id)
    assert event["cover_url"] == f"/api/events/{draft.event_id}/cover"
    served = get(draft.get_path)
    assert served.status == 200 and served.body == data


def test_public_cover_ignores_authorization(live):
    assert upload(live, png_bytes()).status == 200
    reply = send_raw("GET", live.get_path, headers={"Authorization": "Bearer nonsense"})
    assert reply.status == 200


def _sb(reply):
    return reply.status, reply.body


# --- public read: 404 cases -------------------------------------------------------------


def test_published_event_without_cover_is_404(live):
    assert_error_body(*_sb(get(live.get_path)), 404, "not_found")


@pytest.mark.parametrize("bad", [str(uuid.uuid4()), "not-a-uuid", "%27%20OR%201=1"])
def test_unknown_or_malformed_event_cover_is_404(bad):
    assert_error_body(*_sb(get(f"/api/events/{bad}/cover")), 404, "not_found")


def test_db_assisted_cancelled_event_cover_is_404_and_upload_is_409(live, cancel_in_db):
    assert upload(live, png_bytes()).status == 200
    cancel_in_db(live.event_id)
    assert_error_body(*_sb(get(live.get_path)), 404, "not_found")
    assert_error_body(*_sb(upload(live, png_bytes())), 409, "event_cancelled")


def test_db_assisted_cancelled_event_still_checks_the_file_first(live, cancel_in_db):
    cancel_in_db(live.event_id)
    # 400 comes before 409 in the spec's precedence.
    reply = upload(live, b"GIF89a" + b"\x00" * 50)
    assert_error_body(*_sb(reply), 400, "unsupported_media_type")


# --- type sniffing ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        b"GIF89a" + b"\x00" * 100,
        b"<svg xmlns='http://www.w3.org/2000/svg'></svg>",
        b"%PDF-1.7\n",
        b"RIFF\x00\x00\x00\x00WEBPVP8 ",
        b"\x89PNG\r\n\x1a",  # truncated signature
        b"\xff\xd8",  # truncated JPEG marker
        b"plain text",
    ],
)
def test_non_png_non_jpeg_is_unsupported_media_type(live, data):
    reply = upload(live, data)
    assert_error_body(*_sb(reply), 400, "unsupported_media_type")


def test_lying_filename_and_content_type_do_not_matter(live):
    # A GIF named .png and labelled image/png is refused...
    reply = upload(live, b"GIF89a" + b"\x00" * 64, filename="cover.png", content_type="image/png")
    assert_error_body(*_sb(reply), 400, "unsupported_media_type")
    # ...and a real PNG named .exe and labelled text/html is accepted and served as PNG.
    data = png_bytes(128)
    ok = upload(live, data, filename="evil.exe", content_type="text/html")
    assert ok.status == 200
    served = get(live.get_path)
    assert served.headers["content-type"] == "image/png"
    assert b"evil" not in served.body


def test_rejected_uploads_preserve_the_previous_cover_bytes_and_type(live):
    first = jpeg_bytes(300)
    assert upload(live, first).status == 200
    rejected = [
        upload(live, b"GIF89a" + b"\x00" * 10),  # 400 unsupported_media_type
        upload(live, b""),  # 400 empty
        upload(live, png_bytes(MAX + 1)),  # 413
        send_multipart(live.put_path, [("image", "a.png", "image/png", png_bytes())],
                       live.owner, method="PUT"),  # 400 no file field
        send_raw("PUT", live.put_path, png_bytes(),
                 {"Content-Type": "image/png", **live.owner.auth}),  # 400 not multipart
    ]
    assert [r.status for r in rejected] == [400, 400, 413, 400, 400]
    served = get(live.get_path)
    assert served.status == 200
    assert served.body == first
    assert served.headers["content-type"] == "image/jpeg"


# --- size limits ----------------------------------------------------------------------------


def test_exactly_five_mebibytes_is_accepted(live):
    data = png_bytes(MAX)
    assert upload(live, data).status == 200
    served = get(live.get_path)
    assert served.status == 200 and len(served.body) == MAX and served.body == data


def test_one_byte_over_five_mebibytes_is_413(live):
    reply = upload(live, png_bytes(MAX + 1))
    assert_error_body(*_sb(reply), 413, "payload_too_large")


def test_large_declared_content_length_is_refused_unread(live):
    # Declare a 1 GB body but send only the headers: the server answers 413 at once.
    boundary = "door-big"
    headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(1024 ** 3),
        **live.owner.auth,
    }
    started = time.monotonic()
    reply = send_raw("PUT", live.put_path, b"", headers, timeout=15)
    assert time.monotonic() - started < 10
    assert_error_body(*_sb(reply), 413, "payload_too_large")


def test_chunked_upload_over_the_cap_is_413(live):
    # No Content-Length: 8 MiB in 64 KiB chunks. The cap is enforced while reading.
    boundary = "door-chunked"
    head = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.png\"\r\n"
        "Content-Type: image/png\r\n\r\n"
    ).encode() + png_bytes(64)

    def chunks():
        yield head
        for _ in range(128):
            yield b"\x00" * 65536
        yield f"\r\n--{boundary}--\r\n".encode()

    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}", **live.owner.auth}
    reply = send_raw("PUT", live.put_path, chunks(), headers, chunked=True)
    assert_error_body(*_sb(reply), 413, "payload_too_large")


def test_chunked_upload_under_the_cap_is_accepted(live):
    body, content_type = multipart_body([file_part(png_bytes(200_000))])

    def chunks():
        for i in range(0, len(body), 8192):
            yield body[i:i + 8192]

    headers = {"Content-Type": content_type, **live.owner.auth}
    reply = send_raw("PUT", live.put_path, chunks(), headers, chunked=True)
    assert reply.status == 200
    assert len(get(live.get_path).body) == 200_000


def test_server_stays_up_after_oversized_uploads(local_api, live):
    for _ in range(3):
        assert upload(live, png_bytes(MAX + 10)).status == 413
    assert local_api.send(Request("GET", "/api/health")).status == 200


# --- malformed requests ---------------------------------------------------------------------


def test_empty_file_is_validation_error(live):
    assert_error_body(*_sb(upload(live, b"")), 400, "validation_error")


def test_missing_file_field_is_validation_error(live):
    reply = send_multipart(live.put_path, [("image", "a.png", "image/png", png_bytes())],
                           live.owner, method="PUT")
    assert_error_body(*_sb(reply), 400, "validation_error")


def test_file_sent_as_plain_field_is_validation_error(live):
    reply = send_multipart(live.put_path, [("file", None, None, b"hello")], live.owner, method="PUT")
    assert_error_body(*_sb(reply), 400, "validation_error")


def test_two_file_parts_are_validation_error(live):
    parts = [file_part(png_bytes()), file_part(png_bytes())]
    reply = send_multipart(live.put_path, parts, live.owner, method="PUT")
    assert_error_body(*_sb(reply), 400, "validation_error")


@pytest.mark.parametrize("content_type", [None, "application/json", "image/png",
                                          "multipart/form-data", "application/x-www-form-urlencoded"])
def test_not_multipart_is_validation_error(live, content_type):
    headers = {"Content-Length": str(len(png_bytes())), **live.owner.auth}
    if content_type:
        headers["Content-Type"] = content_type
    reply = send_raw("PUT", live.put_path, png_bytes(), headers)
    assert_error_body(*_sb(reply), 400, "validation_error")


def test_wrong_boundary_and_truncated_bodies_are_400_never_500(live):
    body, _ = multipart_body([file_part(png_bytes())], boundary="right")
    cases = [
        (body, "multipart/form-data; boundary=wrong"),
        (body[: len(body) // 2], "multipart/form-data; boundary=right"),
        (b"garbage\r\n\r\n", "multipart/form-data; boundary=right"),
    ]
    for raw, content_type in cases:
        headers = {"Content-Type": content_type, "Content-Length": str(len(raw)), **live.owner.auth}
        reply = send_raw("PUT", live.put_path, raw, headers)
        assert_error_body(*_sb(reply), 400, "validation_error")
    assert_error_body(*_sb(get(live.get_path)), 404, "not_found")  # nothing stored


def test_extra_form_fields_are_ignored(live):
    parts = [("note", None, None, b"hello"), file_part(png_bytes())]
    reply = send_multipart(live.put_path, parts, live.owner, method="PUT")
    assert reply.status == 200


# --- permissions and precedence -------------------------------------------------------------


def test_upload_needs_a_token(live):
    reply = send_multipart(live.put_path, [file_part(png_bytes())], None, method="PUT")
    assert_error_body(*_sb(reply), 401, "unauthenticated")


def test_non_member_gets_404_even_with_a_bad_file(local_api, live):
    stranger = register(local_api)
    assert_error_body(*_sb(upload(live, b"GIF89a", user=stranger)), 404, "not_found")
    assert_error_body(*_sb(upload(live, png_bytes(), user=stranger)), 404, "not_found")


def test_owner_of_another_org_gets_404(local_api, live):
    other = _event(local_api, published=True)
    reply = upload(live, png_bytes(), user=other.owner)
    assert_error_body(*_sb(reply), 404, "not_found")
    # The other org's own event id under this org's path is also a 404.
    path = f"/api/orgs/{live.org_id}/events/{other.event_id}/cover"
    reply = send_multipart(path, [file_part(png_bytes())], live.owner, method="PUT")
    assert_error_body(*_sb(reply), 404, "not_found")


@pytest.mark.parametrize("bad", [str(uuid.uuid4()), "nope"])
def test_unknown_event_or_org_in_upload_path_is_404(live, bad):
    for path in (f"/api/orgs/{live.org_id}/events/{bad}/cover",
                 f"/api/orgs/{bad}/events/{live.event_id}/cover"):
        reply = send_multipart(path, [file_part(b"not an image")], live.owner, method="PUT")
        assert_error_body(*_sb(reply), 404, "not_found")


def test_early_rejection_still_reaches_a_client_that_writes_everything_first(live):
    # 4 MiB body, no token: the server drains it and the client still reads the 401.
    reply = send_multipart(live.put_path, [file_part(png_bytes(4 * 1024 * 1024))], None, method="PUT")
    assert_error_body(*_sb(reply), 401, "unauthenticated")


def test_db_assisted_staff_can_upload(local_api, live, make_staff):
    staff = register(local_api)
    make_staff(live.org_id, staff)
    assert upload(live, png_bytes(), user=staff).status == 200


def test_concurrent_uploads_leave_one_complete_cover(live):
    payloads = [png_bytes(10_000 + i) for i in range(4)] + [jpeg_bytes(20_000 + i) for i in range(4)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(lambda d: upload(live, d).status, payloads))
    assert statuses == [200] * 8
    served = get(live.get_path)
    assert served.status == 200
    assert served.body in payloads
    expected = "image/png" if served.body.startswith(b"\x89PNG") else "image/jpeg"
    assert served.headers["content-type"] == expected
