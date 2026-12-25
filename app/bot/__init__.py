"""Telegram bot process."""

from app.services.premium_emoji import install

install()  # every Bot created after this (bot, cron runner, workers) sends animated emoji
