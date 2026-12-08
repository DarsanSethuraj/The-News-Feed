from celery_app import celery
from database import SessionLocal
from models import Article, DeliveryLog
from datetime import datetime, timedelta
from pathlib import Path
import time


@celery.task
def cleanup_old_data():

    db = SessionLocal()

    try:

        
        upload_dir = Path("uploads/articles")
        if upload_dir.exists():
            cutoff_ts = time.time() - (24 * 3600)
            for f in upload_dir.iterdir():
                if f.is_file() and f.stat().st_mtime < cutoff_ts:
                    f.unlink(missing_ok=True)

        article_cutoff = (
            datetime.utcnow() - timedelta(hours=12)
        )

        log_cutoff = (
            datetime.utcnow() - timedelta(hours=24)
        )

        db.query(Article).filter(
            Article.created_at < article_cutoff
        ).delete(synchronize_session=False)

        db.query(DeliveryLog).filter(
            DeliveryLog.delivered_at < log_cutoff
        ).delete(synchronize_session=False)

        db.commit()

        print("Old data cleaned successfully")

    except Exception as e:

        db.rollback()

        print(f"Cleanup task failed: {e}")

    finally:

        db.close()