"""Bounded multipart parsing and attachment-only responses."""
from django.http import HttpResponse
from django.utils.http import content_disposition_header
from rest_framework import status
from rest_framework.exceptions import APIException, ParseError
from rest_framework.parsers import MultiPartParser

from .evidence_files import MAX_EVIDENCE_BYTES


class EvidenceUploadTooLarge(APIException):
    status_code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    default_detail = "Evidence upload exceeds 5 MiB."


class EvidenceMultipartParser(MultiPartParser):
    def parse(self, stream, media_type=None, parser_context=None):
        length = parser_context["request"].META.get("CONTENT_LENGTH", "")
        # Check the size before multipart parsing, including parsing during CSRF validation.
        if not length or len(length) > 10 or not length.isascii() or not length.isdecimal():
            raise ParseError("A bounded multipart upload is required.")
        if int(length) > MAX_EVIDENCE_BYTES + 8192:
            raise EvidenceUploadTooLarge()
        return super().parse(stream, media_type, parser_context)


def evidence_download_response(item, content, *, download):
    response = HttpResponse(content if download else b"", content_type="application/octet-stream")
    response["Content-Disposition"] = content_disposition_header(as_attachment=True, filename=item.filename)
    response["Content-Length"] = str(item.size_bytes)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "sandbox"
    return response
