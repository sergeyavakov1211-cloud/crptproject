#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Скрипт для автоматического клейма поинтов в Canopy Network.
Воспроизводит все запросы из HAR-файла (nonce, verify, claim и др.)
с подстановкой адреса кошелька и сохранением сессии.
"""

import json
import logging
import random
import time
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Any

try:
    from curl_cffi import requests as curl_requests
except ImportError:
    raise ImportError("Установите curl_cffi: pip install curl_cffi")


# ---------- Конфигурация по умолчанию ----------
DEFAULT_CONFIG = {
    "har_file": "har/claim_2026-08-29.har",
    "wallet_file": "wallet.txt",
    "proxy_file": "proxy.txt",
    "impersonate": "chrome110",
    "timeout": 30,
    "max_retries": 1,
    "retry_backoff": 5,
    "delay_before": [3, 7],
    "delay_between": [5, 10],
    "log_level": "INFO",
    "log_file": "claim.log"
}


# ---------- Вспомогательные функции ----------
def load_config(config_path: Path) -> Dict:
    if config_path.exists():
        with open(config_path, "r", encoding="utf-8") as f:
            config = json.load(f)
            for key, value in DEFAULT_CONFIG.items():
                if key not in config:
                    config[key] = value
            return config
    else:
        logging.warning("config.json не найден, используются настройки по умолчанию")
        return DEFAULT_CONFIG.copy()


def load_wallet(wallet_file: str) -> str:
    path = Path(wallet_file)
    if not path.exists():
        raise FileNotFoundError(f"Файл кошелька не найден: {wallet_file}")
    with open(path, "r", encoding="utf-8") as f:
        addr = f.read().strip()
    if not addr.startswith("0x"):
        raise ValueError("Адрес кошелька должен начинаться с 0x")
    return addr


def load_proxy(proxy_file: str) -> Optional[Dict]:
    path = Path(proxy_file)
    if not path.exists():
        return None
    with open(path, "r", encoding="utf-8") as f:
        # Читаем только первую непустую строку
        lines = [line.strip() for line in f if line.strip()]
        if not lines:
            return None
        proxy_str = lines[0]
    return {"http": proxy_str, "https": proxy_str}


def prepare_request_data(req: Dict, wallet_address: str) -> Dict:
    """
    Подготавливает данные запроса: подставляет адрес кошелька в тело/параметры.
    """
    url = req["url"]
    method = req["method"]
    headers = req.get("headers", {}).copy()
    body = req.get("body", {})

    # Если тело — строка, пытаемся парсить JSON
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except:
            pass

    # Подстановка кошелька (если поле присутствует)
    if isinstance(body, dict):
        # Список возможных ключей для адреса
        for key in ["wallet", "address", "wallet_address", "canopy_wallet_address"]:
            if key in body:
                body[key] = wallet_address
                break
        # Если есть вложенный data
        if "data" in body and isinstance(body["data"], dict):
            for key in ["wallet", "address", "wallet_address"]:
                if key in body["data"]:
                    body["data"][key] = wallet_address
                    break

    # Обновляем Content-Length
    body_str = json.dumps(body, separators=(",", ":")) if isinstance(body, dict) else str(body)
    headers["Content-Length"] = str(len(body_str.encode("utf-8")))

    return {
        "url": url,
        "method": method,
        "headers": headers,
        "body": body_str if isinstance(body, dict) else body
    }


def send_request(session, prepared: Dict, proxy: Optional[Dict], timeout: int) -> Dict:
    headers = prepared["headers"].copy()
    headers.pop("Content-Length", None)
    headers.pop("Host", None)

    method = prepared["method"].upper()
    url = prepared["url"]
    body = prepared["body"]

    kwargs = {
        "headers": headers,
        "timeout": timeout,
        "proxies": proxy,
        "impersonate": None,
    }

    if method == "GET":
        resp = session.get(url, **kwargs)
    elif method == "POST":
        if isinstance(body, str):
            resp = session.post(url, data=body, **kwargs)
        else:
            resp = session.post(url, json=body, **kwargs)
    elif method == "PUT":
        resp = session.put(url, data=body, **kwargs)
    elif method == "DELETE":
        resp = session.delete(url, **kwargs)
    else:
        raise ValueError(f"Неподдерживаемый метод: {method}")

    return {
        "status_code": resp.status_code,
        "headers": dict(resp.headers),
        "text": resp.text,
        "json": resp.json() if resp.headers.get("content-type", "").startswith("application/json") else None
    }


# ---------- Основная функция клейма ----------
def claim(config: Dict) -> bool:
    # Настройка логирования
    log_level = getattr(logging, config.get("log_level", "INFO").upper())
    log_file = config.get("log_file", "claim.log")
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler()
        ]
    )

    # Загрузка кошелька
    try:
        wallet_address = load_wallet(config["wallet_file"])
    except Exception as e:
        logging.error("Ошибка загрузки кошелька: %s", e)
        return False

    # Загрузка прокси
    proxy = None
    if config.get("proxy_file"):
        proxy = load_proxy(config["proxy_file"])
        if proxy:
            logging.info("Используется прокси: %s", proxy["http"])
        else:
            logging.info("Прокси не указан, работа без прокси")

    # Парсинг HAR
    har_path = Path(config["har_file"])
    if not har_path.exists():
        logging.error("HAR-файл не найден: %s", har_path)
        return False

    with open(har_path, "r", encoding="utf-8") as f:
        har_data = json.load(f)

    entries = har_data.get("log", {}).get("entries", [])
    if not entries:
        logging.error("В HAR нет записей")
        return False

    # Собираем все POST-запросы к /api/v1/ (сохраняя порядок)
    api_requests = []
    for entry in entries:
        req = entry["request"]
        method = req["method"].upper()
        url = req["url"]
        if method == "POST" and "/api/v1/" in url:
            api_requests.append({
                "method": method,
                "url": url,
                "headers": {h["name"]: h["value"] for h in req.get("headers", [])},
                "body": req.get("postData", {}).get("text", "{}")
            })

    if not api_requests:
        logging.error("Не найдено POST-запросов к /api/v1/ в HAR-файле")
        return False

    logging.info("Найдено %d запросов к API", len(api_requests))

    # Создаём сессию с impersonate
    impersonate = config.get("impersonate", "chrome110")
    logging.info("Используется impersonate: %s", impersonate)
    session = curl_requests.Session(impersonate=impersonate)

    # Задержка перед началом
    delay_before = config.get("delay_before", [3, 7])
    delay = random.uniform(*delay_before)
    logging.info("Задержка перед началом: %.1f сек", delay)
    time.sleep(delay)

    # Параметры ретраев
    max_retries = config.get("max_retries", 1)
    retry_backoff = config.get("retry_backoff", 5)
    timeout = config.get("timeout", 30)
    delay_between = config.get("delay_between", [5, 10])

    # Проходим по всем запросам
    for idx, req in enumerate(api_requests):
        prepared = prepare_request_data(req, wallet_address)

        logging.info("-" * 60)
        logging.info("[%d/%d] %s %s", idx + 1, len(api_requests), prepared["method"], prepared["url"][:80])
        logging.debug("Заголовки: %s", json.dumps(prepared["headers"], indent=2, ensure_ascii=False))
        if prepared["body"]:
            logging.debug("Тело: %s", prepared["body"][:500])

        success = False
        for attempt in range(1, max_retries + 2):
            try:
                response = send_request(session, prepared, proxy, timeout)
                status = response["status_code"]
                logging.info("Ответ: %d", status)
                logging.debug("Тело ответа: %s", response["text"][:500])

                # Успех
                if status in (200, 201):
                    success = True
                    break

                # Повторяемые ошибки
                if status in (429, 503, 408, 504):
                    if attempt <= max_retries:
                        retry_after = response["headers"].get("Retry-After")
                        if retry_after:
                            try:
                                wait = int(retry_after) + random.uniform(0.5, 1.5)
                            except:
                                wait = retry_backoff ** attempt + random.uniform(0, 1)
                        else:
                            wait = retry_backoff ** attempt + random.uniform(0, 1)
                        logging.warning("Получен %d, повтор через %.1f сек (попытка %d/%d)",
                                        status, wait, attempt, max_retries)
                        time.sleep(wait)
                        continue
                    else:
                        logging.error("Достигнуто максимальное число попыток для %s", prepared["url"])
                        return False

                # Другие ошибки (400, 401, 403, 500 и т.д.) – пробуем повторить, но с меньшей надеждой
                else:
                    if attempt <= max_retries:
                        wait = retry_backoff ** attempt + random.uniform(0, 1)
                        logging.warning("Неожиданный статус %d, повтор через %.1f сек", status, wait)
                        time.sleep(wait)
                    else:
                        logging.error("Запрос завершился с ошибкой %d", status)
                        return False

            except Exception as exc:
                logging.error("Ошибка при отправке запроса: %s", exc)
                logging.debug(traceback.format_exc())
                if attempt <= max_retries:
                    wait = retry_backoff ** attempt + random.uniform(0, 1)
                    logging.info("Повтор через %.1f сек", wait)
                    time.sleep(wait)
                else:
                    logging.error("Достигнуто максимальное число попыток")
                    return False

        if not success:
            logging.error("Не удалось выполнить запрос после %d попыток", max_retries + 1)
            return False

        # Пауза между запросами
        if idx < len(api_requests) - 1:
            delay = random.uniform(*delay_between)
            logging.debug("Пауза между запросами: %.1f сек", delay)
            time.sleep(delay)

    logging.info("=" * 60)
    logging.info("Клейм завершён успешно!")
    logging.info("=" * 60)
    return True


def main() -> None:
    config_path = Path(__file__).parent / "config.json"
    config = load_config(config_path)

    try:
        success = claim(config)
        exit_code = 0 if success else 1
    except Exception as exc:
        logging.error("Критическая ошибка: %s", exc)
        logging.debug(traceback.format_exc())
        exit_code = 1

    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()