"""A storage in an S3 bucket. Needs the `s3` extra (boto3)."""

import os

#: The most keys S3 deletes in one request
_DELETE_BATCH_SIZE = 1000


class S3Storage:
    """A storage in the S3 bucket `bucket`, optionally under the key prefix
    `location`. `client` is a boto3 S3 client; by default one is created from
    the environment's credentials."""

    def __init__(self, bucket, client=None, location=""):
        if client is None:
            try:
                import boto3
            except ImportError as exc:
                raise ImportError(
                    "S3Storage needs boto3: install topobank-file-processing[s3]."
                ) from exc
            client = boto3.client("s3")
        self.bucket = bucket
        self.client = client
        self.location = location.strip("/")

    def _key(self, key):
        return f"{self.location}/{key}" if self.location else key

    def download(self, key, path):
        try:
            self.client.download_file(self.bucket, self._key(key), path)
        except Exception as exc:
            # botocore's ClientError, recognized without importing it
            code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
            if code in ("404", "NoSuchKey", "NotFound"):
                raise FileNotFoundError(key) from exc
            raise

    def upload(self, path, key):
        self.client.upload_file(path, self.bucket, self._key(key))
        return os.path.getsize(path)

    def delete(self, keys):
        keys = list(keys)
        for start in range(0, len(keys), _DELETE_BATCH_SIZE):
            batch = keys[start : start + _DELETE_BATCH_SIZE]
            response = self.client.delete_objects(
                Bucket=self.bucket,
                Delete={
                    "Objects": [{"Key": self._key(key)} for key in batch],
                    "Quiet": True,
                },
            )
            errors = response.get("Errors") or []
            if errors:
                raise OSError(
                    f"Could not delete {len(errors)} file(s), e.g. "
                    f"{errors[0].get('Key')}: {errors[0].get('Message')}"
                )
