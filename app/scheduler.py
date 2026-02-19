from apscheduler.schedulers.background import BackgroundScheduler

SCHEDULER = BackgroundScheduler()


def start_scheduler():
    if not SCHEDULER.running:
        SCHEDULER.start()


def stop_scheduler():
    if SCHEDULER.running:
        SCHEDULER.shutdown(wait=False)
