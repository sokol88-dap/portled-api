"""Give a new Garage store the bucket of originals and the API's key, once.

Compose runs it as ``objectstore-init``, against Garage's admin API, with only the
standard library (docs/operations.md#local-object-store). On a store that already
has them it changes nothing. The key may read and write that bucket and nothing
else: it gets no owner rights on it and may create no bucket. A key that may do
more, as one made by hand can, stops it with an error.
"""

import hmac
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

ADMIN_URL = os.environ["GARAGE_ADMIN_URL"]
ADMIN_TOKEN = os.environ["GARAGE_ADMIN_TOKEN"]
BUCKET = os.environ["PORTLED_OBJECT_STORE__BUCKET"]
KEY_ID = os.environ["PORTLED_OBJECT_STORE__ACCESS_KEY_ID"]
SECRET = os.environ["PORTLED_OBJECT_STORE__SECRET_ACCESS_KEY"]


class NotFound(Exception):
    pass


def call(
    endpoint: str,
    query: dict[str, str] | None = None,
    body: dict[str, object] | None = None,
) -> Any:
    """POST when there is a body, GET otherwise. Garage answers 404 for an unknown
    key or bucket."""
    url = f"{ADMIN_URL}/v2/{endpoint}"
    if query:
        url += f"?{urllib.parse.urlencode(query)}"
    request = urllib.request.Request(
        url,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {ADMIN_TOKEN}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise NotFound() from None
        # Never the body: an answer about a key may quote it.
        sys.exit(f"Garage's admin API answered {error.code} to {endpoint}.")


def ensure_key() -> Any:
    """The key as the store holds it, imported if it wasn't."""
    try:
        key = call("GetKeyInfo", {"id": KEY_ID, "showSecretKey": "true"})
    except NotFound:
        key = call(
            "ImportKey",
            body={
                "accessKeyId": KEY_ID,
                "secretAccessKey": SECRET,
                "name": "portled-api",
            },
        )
        print("Imported the API's key.")
        return key
    if not hmac.compare_digest(key["secretAccessKey"].encode(), SECRET.encode()):
        sys.exit(
            "The store holds the API's key with another secret than"
            " PORTLED_OBJECT_STORE__SECRET_ACCESS_KEY in .env."
        )
    return key


def ensure_bucket() -> str:
    try:
        return call("GetBucketInfo", {"globalAlias": BUCKET})["id"]
    except NotFound:
        created = call("CreateBucket", body={"globalAlias": BUCKET})
        print(f"Created the bucket {BUCKET}.")
        return created["id"]


def check_key_scope(key: Any, bucket_id: str) -> None:
    """Before the key is allowed on the bucket: a grant isn't taken back if this
    script stops, and allowing a key more never takes away what it had."""
    wider = key["permissions"].get("createBucket") or any(
        bucket["id"] != bucket_id or bucket["permissions"].get("owner")
        for bucket in key["buckets"]
    )
    if wider:
        sys.exit(
            f"The API's key may do more than read and write {BUCKET}: create buckets,"
            " use another bucket, or own this one. Take those rights away in Garage,"
            " or give PORTLED_OBJECT_STORE__ACCESS_KEY_ID a new key."
        )


def main() -> None:
    key = ensure_key()
    bucket_id = ensure_bucket()
    check_key_scope(key, bucket_id)
    call(
        "AllowBucketKey",
        body={
            "bucketId": bucket_id,
            "accessKeyId": KEY_ID,
            "permissions": {"read": True, "write": True, "owner": False},
        },
    )
    print(f"The API's key may read and write {BUCKET}, and nothing else.")


if __name__ == "__main__":
    main()
