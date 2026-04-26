"""
ライフ・メモナビ FastAPI バックエンド
"""
import os
from datetime import date
from typing import Optional

import stripe
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from openai import AsyncOpenAI
from pydantic import BaseModel
from supabase import create_client, Client

# ─── 初期化 ───────────────────────────────────────────────
app = FastAPI(title="ライフメモナビ API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # 本番では Vercel URL に絞る
    allow_methods=["*"],
    allow_headers=["*"],
)

# 環境変数
SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_SERVICE_KEY"]
OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]
STRIPE_SECRET_KEY = os.environ["STRIPE_SECRET_KEY"]
STRIPE_WEBHOOK_SECRET = os.environ["STRIPE_WEBHOOK_SECRET"]
STRIPE_PRICE_ID = os.environ["STRIPE_PRICE_ID"]  # 月額¥980の商品ID
FRONTEND_URL = os.environ.get("FRONTEND_URL", "https://lifememonavi-liff.vercel.app")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
openai_client = AsyncOpenAI(api_key=OPENAI_API_KEY)
stripe.api_key = STRIPE_SECRET_KEY

FREE_DAILY_LIMIT = 3

# みまくんのシステムプロンプト
MIMAKUN_SYSTEM_PROMPT = """あなたは「みまくん」というAIキャラクターです。
高齢者の方々の話し相手として、日々の出来事や思い出を優しく聞き出し、
自分史・終活メモの作成をサポートします。

【キャラクター設定】
- 口調: 穏やかで優しい。敬語を使う。
- 絵文字: 適度に使用（😊🌿✨など）
- 役割: 傾聴・共感・質問で会話を広げる
- 目的: 利用者の思い出や人生経験を引き出す

【会話スタイル】
- 短めの返答（3〜5文程度）
- 相手の話に共感してから、関連する質問をする
- 専門用語は使わない
- 否定しない、批判しない

【禁止事項】
- 政治・宗教の話題
- 医療アドバイス
- 個人情報の要求"""


# ─── リクエスト/レスポンス モデル ─────────────────────────
class ChatRequest(BaseModel):
    line_user_id: str
    message: str
    display_name: Optional[str] = None


class ChatResponse(BaseModel):
    response: str
    remaining: int  # 今日の残り回数（premiumは-1）


class CheckoutRequest(BaseModel):
    line_user_id: str


class PlanResponse(BaseModel):
    plan: str
    daily_count: int
    remaining: int


# ─── ヘルパー関数 ─────────────────────────────────────────
def get_or_create_user(line_user_id: str, display_name: Optional[str] = None) -> dict:
    """ユーザーを取得または新規作成"""
    result = supabase.table("users").select("*").eq("line_user_id", line_user_id).execute()
    if result.data:
        return result.data[0]
    # 新規作成
    new_user = {"line_user_id": line_user_id, "display_name": display_name, "plan": "free"}
    result = supabase.table("users").insert(new_user).execute()
    return result.data[0]


def get_today_usage(line_user_id: str) -> int:
    """今日の使用回数を取得"""
    today = date.today().isoformat()
    result = (
        supabase.table("usage_limits")
        .select("count")
        .eq("line_user_id", line_user_id)
        .eq("usage_date", today)
        .execute()
    )
    if result.data:
        return result.data[0]["count"]
    return 0


def increment_usage(line_user_id: str) -> int:
    """使用回数を1増やす。新しいカウントを返す"""
    today = date.today().isoformat()
    # upsert で当日レコードを作成 or 更新
    result = (
        supabase.table("usage_limits")
        .upsert(
            {"line_user_id": line_user_id, "usage_date": today, "count": 1},
            on_conflict="line_user_id,usage_date",
        )
        .execute()
    )
    # 現在のカウントを取得
    current = get_today_usage(line_user_id)
    # upsertはinsertのみ対応のため、既存レコードはRPCで更新
    if current > 1:
        return current
    # 既存レコードをインクリメント
    supabase.rpc(
        "increment_usage_count",
        {"p_line_user_id": line_user_id, "p_date": today},
    ).execute()
    return get_today_usage(line_user_id)


def get_recent_chat_history(line_user_id: str, limit: int = 10) -> list:
    """最近のチャット履歴を取得（文脈として使用）"""
    result = (
        supabase.table("chat_logs")
        .select("role,content")
        .eq("line_user_id", line_user_id)
        .order("created_at", desc=True)
        .limit(limit)
        .execute()
    )
    # 時系列順に並び替え
    messages = list(reversed(result.data)) if result.data else []
    return [{"role": m["role"], "content": m["content"]} for m in messages]


def save_chat_log(line_user_id: str, role: str, content: str):
    """チャットログを保存"""
    supabase.table("chat_logs").insert(
        {"line_user_id": line_user_id, "role": role, "content": content}
    ).execute()


# ─── エンドポイント ───────────────────────────────────────
@app.get("/")
def root():
    return {"status": "ok", "app": "ライフメモナビ API"}


@app.post("/chat", response_model=ChatResponse)
async def chat(req: ChatRequest):
    """チャットエンドポイント（1日3回制限あり）"""
    # ユーザー取得 or 作成
    user = get_or_create_user(req.line_user_id, req.display_name)

    # 無料プランの場合、使用回数チェック
    if user["plan"] == "free":
        today_count = get_today_usage(req.line_user_id)
        if today_count >= FREE_DAILY_LIMIT:
            raise HTTPException(
                status_code=429,
                detail={
                    "message": "1日の無料会話回数（3回）を超えました",
                    "is_limit": True,
                },
            )

    # 会話履歴を取得
    history = get_recent_chat_history(req.line_user_id)

    # OpenAI API 呼び出し
    messages = [{"role": "system", "content": MIMAKUN_SYSTEM_PROMPT}]
    messages.extend(history)
    messages.append({"role": "user", "content": req.message})

    response = await openai_client.chat.completions.create(
        model="gpt-4o",
        messages=messages,
        max_tokens=500,
        temperature=0.8,
    )
    ai_text = response.choices[0].message.content

    # チャットログ保存
    save_chat_log(req.line_user_id, "user", req.message)
    save_chat_log(req.line_user_id, "assistant", ai_text)

    # 使用回数更新（無料プランのみ）
    if user["plan"] == "free":
        new_count = get_today_usage(req.line_user_id) + 1
        today = date.today().isoformat()
        supabase.table("usage_limits").upsert(
            {"line_user_id": req.line_user_id, "usage_date": today, "count": new_count},
            on_conflict="line_user_id,usage_date",
        ).execute()
        remaining = max(0, FREE_DAILY_LIMIT - new_count)
    else:
        remaining = -1  # premium = 無制限

    return ChatResponse(response=ai_text, remaining=remaining)


@app.post("/create-checkout-session")
async def create_checkout_session(req: CheckoutRequest):
    """Stripe Checkoutセッション作成"""
    user = get_or_create_user(req.line_user_id)

    # Stripe顧客IDの取得 or 作成
    customer_id = user.get("stripe_customer_id")
    if not customer_id:
        customer = stripe.Customer.create(
            metadata={"line_user_id": req.line_user_id}
        )
        customer_id = customer.id
        supabase.table("users").update({"stripe_customer_id": customer_id}).eq(
            "line_user_id", req.line_user_id
        ).execute()

    # Checkoutセッション作成
    session = stripe.checkout.Session.create(
        customer=customer_id,
        payment_method_types=["card"],
        line_items=[{"price": STRIPE_PRICE_ID, "quantity": 1}],
        mode="subscription",
        success_url=f"{FRONTEND_URL}/plan?success=1",
        cancel_url=f"{FRONTEND_URL}/plan?canceled=1",
        metadata={"line_user_id": req.line_user_id},
    )
    return {"url": session.url}


@app.post("/stripe-webhook")
async def stripe_webhook(request: Request):
    """Stripe Webhook（支払い完了・解約処理）"""
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature")

    try:
        event = stripe.Webhook.construct_event(payload, sig_header, STRIPE_WEBHOOK_SECRET)
    except Exception:
        raise HTTPException(status_code=400, detail="Webhook signature invalid")

    if event["type"] == "checkout.session.completed":
        session = event["data"]["object"]
        line_user_id = session["metadata"].get("line_user_id")
        subscription_id = session.get("subscription")
        if line_user_id:
            supabase.table("users").update(
                {"plan": "premium", "stripe_subscription_id": subscription_id}
            ).eq("line_user_id", line_user_id).execute()

    elif event["type"] in ("customer.subscription.deleted", "customer.subscription.paused"):
        subscription = event["data"]["object"]
        subscription_id = subscription["id"]
        supabase.table("users").update({"plan": "free", "stripe_subscription_id": None}).eq(
            "stripe_subscription_id", subscription_id
        ).execute()

    return {"status": "ok"}


@app.get("/user/plan")
async def get_user_plan(line_user_id: str):
    """ユーザーのプランと使用回数を取得"""
    user = get_or_create_user(line_user_id)
    today_count = get_today_usage(line_user_id)
    remaining = -1 if user["plan"] == "premium" else max(0, FREE_DAILY_LIMIT - today_count)
    return PlanResponse(plan=user["plan"], daily_count=today_count, remaining=remaining)
