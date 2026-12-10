"""http_client.py — 어댑터 공용 HTTP 요청 헬퍼.

- keep-alive(Session) 재사용으로 새 커넥션 churn을 줄인다 (LH e-Bid가 짧은 시간
  다수 신규 커넥션을 거부하는 패턴 대응).
- 네트워크 오류/타임아웃/429·5xx/비정상 HTTP 200 본문(XML 에러·HTML 점검·빈 응답)에
  대해 지수 백오프 재시도.
- 4xx(403 등, 429 제외) 및 NonRetryableAPIError는 즉시 예외를 올려 원인을 빠르게 노출.
- 로그·예외 메시지에 포함된 API 키 쿼리 파라미터(serviceKey/apiKey/key 등)를
  자동 마스킹하여 공개 저장소 이슈/로그로의 시크릿 유출을 차단한다.
- 기본 User-Agent를 지정한다 (일부 WAF가 기본 python-requests UA를 차단).
"""
import logging
import re
import threading
import time

import requests

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; procurement-tracker/1.0)",
    "Accept": "*/*",
}

RETRYABLE_STATUS = (429, 500, 502, 503, 504)
# 429(Too Many Requests)는 레이트리밋이므로 5xx보다 더 오래 쉬어야 한다.
RATE_LIMIT_STATUS = (429,)
RATE_LIMIT_MIN_WAIT = 30.0   # 429 최소 대기(초) — data.go.kr 일시 초과 대응
MAX_BACKOFF = 120.0          # 대기 상한(초)

# URL 쿼리 또는 로그 문자열에 포함된 API 키/토큰 마스킹 패턴
_SECRET_QUERY_RE = re.compile(
    r"((?:serviceKey|apiKey|authKey|access_token|token|key)\s*=\s*)([^&\s'\"<>)\]]+)",
    re.IGNORECASE,
)


def redact_secrets(text) -> str:
    """문자열 내 serviceKey/apiKey/key 등의 값을 ***로 치환한다."""
    if text is None:
        return ""
    return _SECRET_QUERY_RE.sub(r"\1***", str(text))


class RetryableResponseError(RuntimeError):
    """HTTP 200이지만 빈 본문·HTML 점검·일시 게이트웨이 오류 등 재시도 가능한 응답 오류."""

    def __init__(self, message: str, is_rate_limit: bool = False):
        super().__init__(redact_secrets(message))
        self.is_rate_limit = is_rate_limit


class NonRetryableAPIError(RuntimeError):
    """인증 실패·활용신청 미승인·파라미터 오류 등 재시도 무의미한 API 오류."""

    def __init__(self, message: str, code: str = ""):
        super().__init__(redact_secrets(message))
        self.code = code


class HostRateLimiter:
    """동일 호스트(예: bigdata.kepco.co.kr)를 공유하는 여러 어댑터 간 최소 요청 간격 보장."""

    def __init__(self, min_interval: float = 5.0):
        self.min_interval = float(min_interval)
        self._lock = threading.Lock()
        self._last_ts: float = 0.0

    def wait(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            if self._last_ts > 0:
                remain = self.min_interval - (now - self._last_ts)
                if remain > 0:
                    time.sleep(remain)
            self._last_ts = time.monotonic()


def _sanitize_exception(exc: Exception) -> Exception:
    """requests 예외 메시지에 포함된 쿼리 시크릿을 마스킹한다."""
    if not exc.args:
        return exc
    sanitized_args = tuple(
        redact_secrets(a) if isinstance(a, str) else a for a in exc.args
    )
    if sanitized_args != exc.args:
        exc.args = sanitized_args
    return exc


def _retry_after_seconds(exc):
    """HTTPError의 응답에 Retry-After 헤더가 있으면 초 단위로 반환, 없으면 None."""
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None) or {}
    val = headers.get("Retry-After")
    if not val:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def get_with_retry(url, params, timeout=30, session=None, headers=None,
                   max_retries=4, backoff_base=2.0, sleep_before=0.0, label="",
                   validate_response=None, rate_limiter=None):
    """GET 요청 + 재시도. 성공 시 requests.Response 반환.

    max_retries 회 모두 실패하면 마지막 예외를(시크릿 마스킹 후) 다시 올린다.
    ConnectionError/Timeout/429/5xx/RetryableResponseError만 재시도하며,
    그 외 HTTP 오류(4xx)와 NonRetryableAPIError는 즉시 올린다.
    """
    return _request_with_retry("GET", url, params=params, timeout=timeout,
                               session=session, headers=headers,
                               max_retries=max_retries, backoff_base=backoff_base,
                               sleep_before=sleep_before, label=label,
                               validate_response=validate_response,
                               rate_limiter=rate_limiter)


def post_with_retry(url, json_body=None, data=None, timeout=30, session=None,
                    headers=None, max_retries=4, backoff_base=2.0,
                    sleep_before=0.0, label="", validate_response=None,
                    rate_limiter=None):
    """POST 요청 + 재시도 (XHR JSON API용). 재시도 정책은 GET과 동일."""
    return _request_with_retry("POST", url, json_body=json_body, data=data,
                               timeout=timeout, session=session, headers=headers,
                               max_retries=max_retries, backoff_base=backoff_base,
                               sleep_before=sleep_before, label=label,
                               validate_response=validate_response,
                               rate_limiter=rate_limiter)


def _request_with_retry(method, url, params=None, json_body=None, data=None,
                        timeout=30, session=None, headers=None,
                        max_retries=4, backoff_base=2.0, sleep_before=0.0,
                        label="", validate_response=None, rate_limiter=None):
    sess = session or requests
    hdrs = {**DEFAULT_HEADERS, **(headers or {})}
    last_exc = None
    last_status = None
    last_is_rate_limit = False

    for attempt in range(max_retries):
        if rate_limiter is not None:
            rate_limiter.wait()
        elif sleep_before:
            time.sleep(sleep_before)
        try:
            # sess.get/post로 디스패치 (requests 모듈·Session 양쪽 지원)
            if method == "GET":
                resp = sess.get(url, params=params, timeout=timeout, headers=hdrs)
            else:
                resp = sess.post(url, params=params, json=json_body, data=data,
                                 timeout=timeout, headers=hdrs)
            if resp.status_code in RETRYABLE_STATUS:
                raise requests.HTTPError(
                    "{} Server Error (retryable)".format(resp.status_code), response=resp
                )
            resp.raise_for_status()
            if validate_response is not None:
                validate_response(resp)
            return resp
        except NonRetryableAPIError:
            raise
        except RetryableResponseError as e:
            last_exc = e
            last_status = None
            last_is_rate_limit = e.is_rate_limit
        except requests.HTTPError as e:
            _sanitize_exception(e)
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status not in RETRYABLE_STATUS:
                raise  # 4xx(429 제외) 등 → 재시도 무의미, 즉시 전달
            last_exc = e
            last_status = status
            last_is_rate_limit = status in RATE_LIMIT_STATUS
        except (requests.ConnectionError, requests.Timeout) as e:
            _sanitize_exception(e)
            last_exc = e
            last_status = None
            last_is_rate_limit = False

        if attempt < max_retries - 1:
            wait = backoff_base * (2 ** attempt)
            if last_is_rate_limit or last_status in RATE_LIMIT_STATUS:
                # 레이트리밋은 더 길게. Retry-After 헤더가 있으면 존중.
                wait = max(wait, RATE_LIMIT_MIN_WAIT, _retry_after_seconds(last_exc) or 0)
            wait = min(wait, MAX_BACKOFF)
            logger.warning("[%s] 요청 실패 (attempt %d/%d): %s — %.1fs 후 재시도",
                           label or redact_secrets(url), attempt + 1, max_retries,
                           redact_secrets(last_exc), wait)
            time.sleep(wait)

    raise _sanitize_exception(last_exc)

