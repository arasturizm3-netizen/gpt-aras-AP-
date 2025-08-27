import datetime as dt
from typing import List, Optional, Dict, Any, Tuple
from fastapi import FastAPI, Body
from pydantic import BaseModel, Field

# Mevcut yardımcı fonksiyonun (OBUS çağrısı) sende zaten var:
# obus_core.post_with_session(path: str, payload: dict) -> dict
from obus_core import post_with_session

APP_VERSION = "1.1.2"

# OBUS LOG endpoint (gerekirse büyük/kapital adla da deneyebiliriz)
LOGS_ENDPOINT_PRIMARY = "/web/webagentlogsbydate"
LOGS_ENDPOINT_FALLBACK = "/web/WebAgentLogsByDate"

app = FastAPI(
    title="OBUS Satış & İade API",
    version=APP_VERSION,
)

# ----------------- Request Body Modelleri -----------------

class SalesRefundsBody(BaseModel):
    startDate: str = Field(..., description="YYYY-MM-DD")
    endDate: str = Field(..., description="YYYY-MM-DD")
    creation_time: int = Field(1, description="1: order creation time, 0: sales/sales-date time")

class SalesRefundsByUsersBody(SalesRefundsBody):
    userIds: List[int] = Field(default_factory=list, description="Kullanıcı ID listesi (boş = tüm kullanıcılar)")
    branchId: Optional[int] = Field(None, description="Şube ID (opsiyonel)")

# ----------------- Yardımcılar -----------------

STATE_SALE = {"purchased", "sale", "sold"}
STATE_REFUND = {"refunded", "purchaserefunded", "cancelled"}

def _as_float(v) -> Optional[float]:
    if v is None:
        return None
    try:
        if isinstance(v, (int, float)):
            return float(v)
        return float(str(v).replace(",", "."))
    except Exception:
        return None

def _row_amount(row: Dict[str, Any]) -> Optional[float]:
    # Log satırındaki muhtemel tutar anahtarları
    for k in ("total-amount", "totalAmount", "amount", "price", "fare", "sales-person-price"):
        if k in row and row[k] is not None:
            val = _as_float(row[k])
            if val is not None:
                return val
    return None

def _normalize_state(s: Any) -> str:
    return str(s or "").strip().lower()

def _is_refund_state(s: str) -> bool:
    s = _normalize_state(s)
    return ("refund" in s) or (s in STATE_REFUND)

def _is_sale_state(s: str) -> bool:
    s = _normalize_state(s)
    return (s in STATE_SALE)

def _fetch_logs(start_date: str, end_date: str, creation_time: int,
                branch_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """
    OBUS'tan WebAgentLogsByDate ile LOG verisini çeker.
    Tek toplu çağrı: PNR/Ticket kullanılmaz.
    """
    payload = {
        "data": {
            "start-date": f"{start_date}T00:00:01.00Z",
            "end-date": f"{end_date}T23:59:59.00Z",
            "is-order-creation-time": int(creation_time),
        }
    }
    if branch_id is not None:
        payload["data"]["branch-id"] = branch_id

    # PRIMARY dene
    resp = post_with_session(LOGS_ENDPOINT_PRIMARY, payload) or {}
    data = resp.get("data")
    if not data:
        # FALLBACK dene (bazı kurulumlarda isim cinsiyeti değişebiliyor)
        resp = post_with_session(LOGS_ENDPOINT_FALLBACK, payload) or {}
        data = resp.get("data")

    # Log listesi alan adı değişken olabilir; hataya düşmemek için tolerant yaklaş
    # Örn: {"data":{"logs":[...]}} veya {"data":[...]} veya {"logs":[...]}
    if isinstance(data, dict):
        logs = data.get("logs") or data.get("items") or []
    elif isinstance(data, list):
        logs = data
    else:
        logs = []

    # Sadece dict olanları bırak
    return [row for row in logs if isinstance(row, dict)]

def _summarize_from_logs(logs: List[Dict[str, Any]],
                         filter_user_id: Optional[int] = None,
                         filter_branch_id: Optional[int] = None) -> Tuple[Dict[str, float], Dict[str, int]]:
    """
    LOG'lardan hem ₺ toplamı hem adet toplamlarını çıkarır.
    Tutar bulunamazsa adet kullanılacaktır.
    Döndürür: (amounts, counts)
      amounts: {"totalSales": float, "totalRefunds": float, "netRevenue": float}
      counts:  {"salesCount": int, "refundCount": int}
    """
    total_sales = 0.0
    total_refunds = 0.0
    sales_cnt = 0
    refund_cnt = 0

    for row in logs:
        uid = row.get("user-id") or row.get("sales-user-id")
        bid = row.get("branch-id") or row.get("sales-branch-id")
        if filter_user_id is not None and uid != filter_user_id:
            continue
        if filter_branch_id is not None and bid != filter_branch_id:
            continue

        st = _normalize_state(row.get("state"))
        amt = _row_amount(row)  # None olabilir

        if _is_refund_state(st):
            refund_cnt += 1
            if amt is not None:
                total_refunds += amt
        elif _is_sale_state(st):
            sales_cnt += 1
            if amt is not None:
                total_sales += amt

    return (
        {
            "totalSales": round(total_sales, 2),
            "totalRefunds": round(total_refunds, 2),
            "netRevenue": round(total_sales - total_refunds, 2),
        },
        {
            "salesCount": sales_cnt,
            "refundCount": refund_cnt,
        },
    )

def _unique_user_ids_from_logs(logs: List[Dict[str, Any]], branch_id: Optional[int]) -> List[int]:
    s = set()
    for row in logs:
        bid = row.get("branch-id") or row.get("sales-branch-id")
        if branch_id is not None and bid != branch_id:
            continue
        uid = row.get("user-id") or row.get("sales-user-id")
        if isinstance(uid, int):
            s.add(uid)
    return sorted(s)

# ----------------- Endpoints -----------------

@app.get("/", summary="Health")
def root():
    return {
        "ok": True,
        "message": "OBUS Bridge API aktif",
        "version": APP_VERSION,
        "endpoints": ["/getsession", "/getSalesAndRefunds", "/getSalesAndRefundsByUsers", "/healthz"],
    }

@app.get("/healthz", summary="Liveness/Readiness")
def healthz():
    return {"status": "ok", "ts": dt.datetime.utcnow().isoformat() + "Z"}

@app.post("/getSalesAndRefunds", summary="Tarihe göre satış ve iade özeti", operation_id="getSalesAndRefunds")
def get_sales_and_refunds(body: SalesRefundsBody = Body(...)):
    logs = _fetch_logs(body.startDate, body.endDate, body.creation_time)
    if not logs:
        return {"status": 200, "summary": None}

    amounts, counts = _summarize_from_logs(logs)

    # Tercih: önce ₺ varsa ₺ döndür; yoksa adet döndür
    if amounts["totalSales"] or amounts["totalRefunds"]:
        return {"status": 200, "summary": amounts}

    if counts["salesCount"] or counts["refundCount"]:
        return {"status": 200, "summary": counts}

    return {"status": 200, "summary": None}

@app.post("/getSalesAndRefundsByUsers", summary="Kullanıcı bazlı satış/iade özeti", operation_id="getSalesAndRefundsByUsers")
def get_sales_and_refunds_by_users(body: SalesRefundsByUsersBody = Body(...)):
    logs = _fetch_logs(body.startDate, body.endDate, body.creation_time, branch_id=body.branchId)
    if not logs:
        return {
            "ok": True,
            "range": {
                "startDate": body.startDate,
                "endDate": body.endDate,
                "creation_time": body.creation_time,
                "branchId": body.branchId,
            },
            "results": [],
            "teamSummary": None,
        }

    # userIds boş ise: loglardan kullanıcıları çıkar (şube filtresi zaten fetch'te uygulandı)
    user_ids = body.userIds if body.userIds else _unique_user_ids_from_logs(logs, branch_id=body.branchId)

    results = []
    # Takım özetini hem ₺ hem adet için ayrı topla; sonra yeknesak döndür
    team_sales_amt = 0.0
    team_ref_amt = 0.0
    team_sales_cnt = 0
    team_ref_cnt = 0

    for uid in user_ids:
        amounts, counts = _summarize_from_logs(logs, filter_user_id=uid, filter_branch_id=body.branchId)

        # Kullanıcı özeti: ₺ varsa ₺, yoksa adet
        summary: Optional[Dict[str, Any]] = None
        if amounts["totalSales"] or amounts["totalRefunds"]:
            summary = amounts
            team_sales_amt += amounts["totalSales"]
            team_ref_amt += amounts["totalRefunds"]
        elif counts["salesCount"] or counts["refundCount"]:
            summary = counts
            team_sales_cnt += counts["salesCount"]
            team_ref_cnt += counts["refundCount"]

        results.append({"userId": uid, "status": 200, "summary": summary})

    # Team summary üret
    teamSummary = None
    if team_sales_amt or team_ref_amt:
        teamSummary = {
            "totalSales": round(team_sales_amt, 2),
            "totalRefunds": round(team_ref_amt, 2),
            "netRevenue": round(team_sales_amt - team_ref_amt, 2),
        }
    elif team_sales_cnt or team_ref_cnt:
        teamSummary = {"salesCount": team_sales_cnt, "refundCount": team_ref_cnt}

    return {
        "ok": True,
        "range": {
            "startDate": body.startDate,
            "endDate": body.endDate,
            "creation_time": body.creation_time,
            "branchId": body.branchId,
        },
        "results": results,
        "teamSummary": teamSummary,
    }
