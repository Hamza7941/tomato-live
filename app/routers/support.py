from fastapi import APIRouter, Depends

from app.schemas import SupportIn
from app.security import Principal, get_principal
from app.services.support import answer_question

router = APIRouter(prefix="/support", tags=["support"])


@router.post("/ask", summary="Ask about an order ('where is my order?', 'why is it late?'). Grounded in tool calls over real data.")
async def ask(body: SupportIn, principal: Principal = Depends(get_principal)):
    return await answer_question(principal, body.question, body.order_id)
