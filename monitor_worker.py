"""Runs the site monitors: python monitor_worker.py

A process of its own, so the number of web workers does not change how often
each site is checked.
"""
import logging
import signal
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from dotenv import load_dotenv

load_dotenv()

from pymongo.errors import PyMongoError  # noqa: E402

from utils.monitors import (  # noqa: E402
    beat, certificate_due, claim_due, read_certificate_expiry, record_certificate, record_check, run_check,
)

CONCURRENCY = 20
TICK_SECONDS = 1
BEAT_SECONDS = 10
logger = logging.getLogger('alertally.monitor')


def check_monitor(monitor):
    try:
        result = run_check(monitor)
        record_check(monitor, result, datetime.now(UTC))
        if certificate_due(monitor, result, datetime.now(UTC)):
            record_certificate(monitor, read_certificate_expiry(monitor), datetime.now(UTC))
        if not result['ok']:
            logger.info('Check failed: monitor=%s error=%s status=%s',
                        monitor['_id'], result['error'], result['status_code'])
    except Exception:
        # One broken monitor must not stop the others.
        logger.exception('Could not check monitor %s', monitor['_id'])


def run(stop):
    last_beat = None
    pending = set()
    with ThreadPoolExecutor(CONCURRENCY) as pool:
        while not stop.is_set():
            try:
                now = datetime.now(UTC)
                if last_beat is None or (now - last_beat).total_seconds() >= BEAT_SECONDS:
                    beat(now)
                    last_beat = now
                pending = {future for future in pending if not future.done()}
                # Claim only what can start now; the rest stays due.
                while len(pending) < CONCURRENCY and not stop.is_set():
                    monitor = claim_due(datetime.now(UTC))
                    if monitor is None:
                        break
                    pending.add(pool.submit(check_monitor, monitor))
            except PyMongoError:
                logger.exception('MongoDB unavailable; trying again')
            stop.wait(TICK_SECONDS)


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, force=True,
                        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    stop = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: stop.set())
    logger.info('Monitor worker started')
    run(stop)
    logger.info('Monitor worker stopped')


if __name__ == '__main__':
    main()
