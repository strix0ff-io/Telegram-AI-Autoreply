from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer


def create_bot(config):
    session = AiohttpSession(api=TelegramAPIServer.from_base(config.telegram_api_base), timeout=30)
    return Bot(config.bot_token.get_secret_value(), session=session)
