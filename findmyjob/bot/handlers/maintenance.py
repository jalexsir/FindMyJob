"""Очищення листування та відстеження повідомлень користувача."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Sequence

from telegram import Bot, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError
from telegram.ext import BaseHandler, CallbackQueryHandler, ContextTypes

from findmyjob.bot import callbacks as cb
from findmyjob.bot import texts
from findmyjob.bot.keyboards import (
    build_clear_confirm_keyboard, build_info_keyboard, build_intro_continue_keyboard,
    build_reselect_keyboard,
)

from .base import HandlerGroup

# Ліміт Telegram Bot API для deleteMessages за один виклик.
DELETE_CHUNK_SIZE = 100

# Скільки разів пробуємо той самий пакет при flood control чи збої мережі.
DELETE_ATTEMPTS = 3
DELETE_RETRY_DELAY_SECONDS = 1.0
# Довше за це на вимогу Telegram не чекаємо: увесь цей час чат заблокований від
# натискань (throttle.guarded). Решту добере наступне очищення.
DELETE_MAX_WAIT_SECONDS = 30.0

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SweepResult:
    """Чим закінчилось видалення діапазону.

    * `too_old_id` — повідомлення, яке Telegram відмовився видаляти (старше за
      48 годин); усе, що раніше за нього, видалити вже неможливо;
    * `retry_up_to_id` — верхня межа того, що не видалилось через тимчасовий
      збій і що варто спробувати ще раз.
    """

    too_old_id: int | None = None
    retry_up_to_id: int | None = None


async def _delete_batch(bot: Bot, chat_id: int, message_ids: list[int]) -> None:
    """`deleteMessages` з повторами. `BadRequest` віддає одразу: повтор не допоможе."""
    for attempt in range(1, DELETE_ATTEMPTS + 1):
        try:
            await bot.delete_messages(chat_id=chat_id, message_ids=message_ids)
            return
        except BadRequest:
            # Саме перед NetworkError: у PTB BadRequest — його нащадок.
            raise
        except RetryAfter as exc:
            delay = exc.retry_after
            # Залежно від налаштувань PTB це int або timedelta.
            delay = float(getattr(delay, "total_seconds", lambda: delay)())
            if attempt == DELETE_ATTEMPTS or delay > DELETE_MAX_WAIT_SECONDS:
                raise
        except NetworkError:
            if attempt == DELETE_ATTEMPTS:
                raise
            delay = DELETE_RETRY_DELAY_SECONDS
        await asyncio.sleep(delay)


async def sweep_messages(bot: Bot, chat_id: int, message_ids: Sequence[int]) -> SweepResult:
    """Видаляє повідомлення від найновіших до найстаріших.

    Telegram не дає видаляти повідомлення, старші за 48 годин, і одне таке може
    завалити весь пакет разом зі свіжими. Тому відхилений пакет ділимо навпіл,
    доки не дійдемо до самого повідомлення-винуватця. ID зростають із часом, тож
    усе, що раніше за нього, ще старіше — там зупиняємось, а не перебираємо
    решту діапазону.
    """
    ordered = sorted(message_ids)
    # Стек: зверху завжди найновіший із необроблених пакетів.
    stack = [
        ordered[max(0, end - DELETE_CHUNK_SIZE):end]
        for end in range(len(ordered), 0, -DELETE_CHUNK_SIZE)
    ][::-1]

    while stack:
        batch = stack.pop()
        try:
            await _delete_batch(bot, chat_id, batch)
        except BadRequest as exc:
            if len(batch) == 1:
                logger.info(
                    "[ОЧИЩЕННЯ] чат %s: зупинка на повідомленні %d — %s",
                    chat_id, batch[0], exc,
                )
                return SweepResult(too_old_id=batch[0])
            middle = len(batch) // 2
            stack += [batch[:middle], batch[middle:]]
        except TelegramError as exc:
            logger.warning(
                "[ОЧИЩЕННЯ] чат %s: обірвалось на %d..%d — %s",
                chat_id, batch[0], batch[-1], exc,
            )
            return SweepResult(retry_up_to_id=batch[-1])
    return SweepResult()


class MaintenanceHandlers(HandlerGroup):
    """Обслуговування чату: видалення історії та облік надісланих повідомлень."""

    def handlers(self) -> Sequence[BaseHandler]:
        return (
            # CB_CLEAR більше не породжується жодною поточною клавіатурою
            # ("⚙️ Ще" прибрано, є пряма кнопка постійного меню) — але
            # обробник лишається навмисно: у чатах могли лишитися старі
            # повідомлення з інлайн-кнопкою "🧹 Очистити листування".
            CallbackQueryHandler(self.clear_history, pattern=cb.exact(cb.CB_CLEAR)),
            CallbackQueryHandler(self.confirm_clear, pattern=cb.exact(cb.CB_CLEAR_YES)),
            CallbackQueryHandler(self.cancel_clear, pattern=cb.exact(cb.CB_CLEAR_NO)),
        )

    async def clear_history(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        await query.answer()
        await self.send_clear_prompt(update, context, chat_id=query.message.chat_id)

    async def send_clear_prompt(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, *, chat_id: int
    ) -> None:
        """Питає підтвердження, перш ніж стирати все листування."""
        message = await context.bot.send_message(
            chat_id=chat_id,
            text=texts.MSG_CLEAR_CONFIRM,
            reply_markup=build_clear_confirm_keyboard(),
        )
        self.session(update, context).track(message.message_id)

    async def confirm_clear(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """«Так»: власне очищення — межа діапазону це саме повідомлення підтвердження."""
        query = update.callback_query
        await query.answer(texts.MSG_CLEARING)
        await self.clear_chat(
            update, context, chat_id=query.message.chat_id, last_message_id=query.message.message_id
        )

    async def cancel_clear(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """«Ні»: листування ціле, пропонуємо переобрати категорії пошуку."""
        query = update.callback_query
        await query.answer()
        await query.edit_message_text(
            texts.MSG_RESELECT_PROMPT, reply_markup=build_reselect_keyboard()
        )

    async def clear_chat(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        chat_id: int,
        last_message_id: int,
    ) -> None:
        """Видаляє все листування й повертає користувача до вибору категорій.

        Telegram не дає списку повідомлень чату, тому йдемо суцільним діапазоном
        від найранішого відстеженого id (з `chat_state` у БД, тож переживає
        рестарт) до поточного.

        Верхня межа — НОВЕ інтро, надіслане ще до видалення, а не повідомлення з
        підтвердженням: між ним і натисканням «Так» могли прийти сповіщення чи
        анонс. Їхні id більші, тож раніше вони лишались у чаті, а нижня межа
        перестрибувала через них — і вже жодне наступне очищення їх не бачило.

        Нижня межа пересувається лише ПІСЛЯ видалення: якщо його обірвав
        тимчасовий збій чи рестарт, наступне очищення добере решту.
        """
        session = self.session(update, context)
        session.track(last_message_id)

        # Скидаємо категорії й повертаємось до їх вибору
        self.user_state(update, context).set_categories([])
        session.category_page = 0

        intro = await context.bot.send_message(
            chat_id=chat_id, text=texts.MSG_INTRO, parse_mode=ParseMode.HTML
        )

        first_message_id = session.first_tracked_message_id
        result = await sweep_messages(context.bot, chat_id, [
            message_id
            for message_id in range(first_message_id, intro.message_id)
            if message_id != session.start_message_id
        ])
        if result.retry_up_to_id is None:
            session.reset_tracked(intro.message_id)

        await context.bot.send_message(
            chat_id=chat_id, text=texts.MSG_INTRO_FOOTER,
            reply_markup=build_intro_continue_keyboard(),
        )

    async def track_user_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Запам'ятовує будь-яке повідомлення користувача — щоб потім видалити."""
        if update.message:
            self.session(update, context).track(update.message.message_id)

    async def send_info(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """"💡 Інфо" з постійної клавіатури — доступна всім користувачам."""
        message = await update.message.reply_text(
            texts.MSG_INFO, reply_markup=build_info_keyboard()
        )
        self.session(update, context).track(message.message_id)
