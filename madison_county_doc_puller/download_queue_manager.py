"""
Madison County Document Download - Queue Manager

Manages the download queue from the index database, handling:
- Fetching documents by stage and priority
- Status tracking (pending → in_progress → completed/failed)
- Checkpoint/resumability
- Statistics and progress tracking

Usage:
    from download_queue_manager import DownloadQueueManager

    queue = DownloadQueueManager(db_conn, stage='stage-1')
    batch = queue.fetch_next_batch(limit=100)
    for doc in batch:
        # Download logic...
        queue.mark_completed(doc['id'], gcs_path='/path/to/file.pdf')
"""

import logging
from typing import List, Dict, Optional, Tuple
from datetime import datetime
from pathlib import Path
import psycopg2
from psycopg2.extras import RealDictCursor

logger = logging.getLogger(__name__)

# ============================================================================
# Portal Routing
# ============================================================================

def determine_portal(book: int) -> str:
    """
    Determine which portal to use based on book number.

    Rules:
    - Books < 238: Historical portal
    - Books 238-3971: MID portal
    - Books >= 3972: NEW portal (excluded in Phase 1)

    Args:
        book: Book number

    Returns:
        Portal identifier: 'historical', 'mid', or 'new'
    """
    if book < 238:
        return 'historical'
    elif book >= 238 and book < 3972:
        return 'mid'
    elif book >= 3972:
        return 'new'
    else:
        raise ValueError(f"Invalid book number: {book}")

# ============================================================================
# Stage Configuration
# ============================================================================

STAGE_CONFIGS = {
    'stage-0-test': {
        'name': 'Test Run',
        'description': 'Validate infrastructure with minimal documents',
        'limit': 20,
        'filters': {
            'priority': None,  # Any priority
            'book_ranges': [(1, 50), (238, 300)],  # Sample from each portal
        }
    },
    'stage-historical-all': {
        'name': 'Historical Books Complete',
        'description': 'Download all historical records (Books 1-237)',
        'limit': None,  # No limit - download all
        'filters': {
            'priority': None,  # All priorities
            'book_ranges': [(1, 238)],  # Historical books only
        }
    },
    'stage-historical-single': {
        'name': 'Single Historical Book',
        'description': 'Download a single historical book (specify in code)',
        'limit': None,
        'filters': {
            'priority': None,
            'book_ranges': None,  # Will be set programmatically
            'specific_book': None,  # Set this to download specific book
        }
    },
    'stage-1-small': {
        'name': 'Small Scale',
        'description': 'Download 2,000 documents (Priority 1 & 2)',
        'limit': 2000,
        'filters': {
            'priority': [1, 2],
            'book_ranges': [(1, 50), (238, 300)],
        }
    },
    'stage-2-medium': {
        'name': 'Medium Scale',
        'description': 'Download 50,000 documents (All Priority 1 & 2, sample of 3)',
        'limit': 50000,
        'filters': {
            'priority': [1, 2],  # Will add Priority 3 sample separately
            'book_ranges': None,  # All books
        }
    },
    'stage-3-large': {
        'name': 'Large Scale',
        'description': 'Download remaining MID portal documents',
        'limit': None,  # No limit - process all
        'filters': {
            'priority': [3],
            'book_ranges': [(238, 3972)],
        }
    },
    'stage-4-retry': {
        'name': 'Retry Failed',
        'description': 'Retry previously failed downloads',
        'limit': None,
        'filters': {
            'status': 'failed',
            'max_attempts': 10,  # Downloads are marked failed after 5 attempts
        }
    },
    'stage-mid-filtered': {
        'name': 'MID Portal Filtered Documents',
        'description': 'Download MID portal (Books 238-3971) with specific document types only',
        'limit': None,  # No limit - download all matching
        'filters': {
            'priority': None,  # Any priority
            'book_ranges': [(238, 3972)],  # MID portal only
            'document_types': [
                'DEED', 'RIGHT OF WAY', 'EASEMENT', 'TRUSTEES DEED', 'TRUST AGREEMENT',
                'SUBDIVISION PLATS', 'JUDGMENT OR ORDER', 'MISCELLANEOUS', 'MINERAL DEED',
                'AGREEMENT', 'PROTECTIVE COVENANT', 'HEIRSHIP', 'AGREEMENT-DEEDS',
                'ASSIGN OIL GAS  MIN', 'MINERAL RIGHT  ROYA', 'AMENDED PROTECTIVE C',
                'PATENT', 'AMENDMENT(T)', 'DEED RESTRICTIONS', 'REVOCATION  CANCELL',
                'AMENDMENT TO LEASE', 'SUPPLEMENT', 'AFFIDAVIT "T"', 'NOTICE TO RENEW LEAS',
                'TAX DEED', 'Transfer on Death Deed', 'OPTION', 'DECLARATION',
                'MISCELLANEOUS "T"', 'CONTRACT TO SELL', 'LAST WILL AND TESTAM',
                'EMINENT DOMAIN', 'WAIVER', 'AMENDED DECLARATION', 'SUPPLEMENT TO COVENA',
                'DECLARATION OF ROAD', 'SEALED', 'ROYALTY DEED', 'RECISSION OF FORECLO',
                'CORRECTION OF PLAT', 'PROTECTIVE COV TERMI', 'AMENDMENT(W)', 'LIVING WILL',
                'VOID LEASES 16TH SEC', 'MISCELLANEOUS "C"', 'RECEIVER', 'MAP',
                'ARCHITECTURAL REVIEW', 'SURVEYS', 'ENVIRONMENTAL PROTEC', 'CERT OF SALESEIZED',
                'LEASE ASSIGNMENT', 'ASSIGNMENT OF LEASES', 'LEASE CONTRACT', '- [DEED 90W]'
            ]
        }
    }
}

DEFAULT_MAX_ATTEMPTS = 5

# Sort key for the queue. The id makes it unique, so paging never skips or
# repeats a document.
QUEUE_ORDER = "COALESCE(download_priority, 99), book, page, id"

# ============================================================================
# Download Queue Manager
# ============================================================================

class DownloadQueueManager:
    """
    Manages document download queue from index database.

    Handles fetching documents, status tracking, checkpoints, and statistics.
    """

    def __init__(self, conn, stage: str = 'stage-1-small', batch_size: int = 100):
        """
        Initialize queue manager.

        Args:
            conn: Database connection
            stage: Stage identifier (e.g., 'stage-1-small')
            batch_size: Number of documents to fetch per batch
        """
        self.conn = conn
        self.stage = stage
        self.batch_size = batch_size

        if stage not in STAGE_CONFIGS:
            raise ValueError(f"Unknown stage: {stage}. Valid stages: {list(STAGE_CONFIGS.keys())}")

        self.config = STAGE_CONFIGS[stage]
        self.max_attempts = self.config['filters'].get('max_attempts', DEFAULT_MAX_ATTEMPTS)
        self.cursor_position = None  # Sort key of the last document handed out
        self.fetched_count = 0

        logger.info(f"Initialized queue manager for {self.config['name']}")

    def _build_filter_where_clause(self, include_status: bool = True) -> Tuple[str, List]:
        """
        Build WHERE clause based on stage configuration filters.

        Args:
            include_status: Whether to select only documents this stage should download

        Returns:
            Tuple of (where_clause, params)
        """
        where_clauses = []
        params = []

        if include_status:
            where_clauses.append("download_status = %s")
            params.append(self.config['filters'].get('status', 'pending'))
            where_clauses.append("download_attempts < %s")
            params.append(self.max_attempts)
            where_clauses.append("book IS NOT NULL AND page IS NOT NULL")

        # Priority filter
        if self.config['filters'].get('priority'):
            priorities = self.config['filters']['priority']
            where_clauses.append(f"download_priority IN ({','.join(['%s'] * len(priorities))})")
            params.extend(priorities)

        # Book range filter
        if self.config['filters'].get('book_ranges'):
            book_conditions = []
            for min_book, max_book in self.config['filters']['book_ranges']:
                book_conditions.append("(book >= %s AND book < %s)")
                params.extend([min_book, max_book])
            where_clauses.append(f"({' OR '.join(book_conditions)})")

        # Document type filter (for filtered stages)
        if self.config['filters'].get('document_types'):
            doc_types = self.config['filters']['document_types']
            # Use instrument_type_parsed column which contains extracted document type
            where_clauses.append(f"instrument_type_parsed IN ({','.join(['%s'] * len(doc_types))})")
            params.extend(doc_types)

        where_clause = " AND ".join(where_clauses) if where_clauses else "1=1"
        return (where_clause, params)

    def fetch_next_batch(self, limit: Optional[int] = None) -> List[Dict]:
        """
        Fetch next batch of documents to download.

        Args:
            limit: Override batch size (optional)

        Returns:
            List of document records as dictionaries
        """
        limit = limit or self.batch_size
        cursor = self.conn.cursor(cursor_factory=RealDictCursor)

        # Build WHERE clause based on stage configuration
        where_clause, params = self._build_filter_where_clause(include_status=True)
        where_clauses = [where_clause]

        # Continue after the last document handed out
        if self.cursor_position:
            where_clauses.append(f"({QUEUE_ORDER}) > (%s, %s, %s, %s)")
            params.extend(self.cursor_position)

        # Stage limit
        if self.config['limit']:
            limit = min(limit, self.config['limit'] - self.fetched_count)
            if limit <= 0:
                logger.info(f"Stage limit reached: {self.fetched_count}/{self.config['limit']}")
                cursor.close()
                return []

        # Build query
        where_clause = " AND ".join(where_clauses)
        query = f"""
            SELECT
                id, source, book_volume, book, page,
                instrument_number,
                instrument_type_parsed, document_type,
                download_priority, download_attempts,
                file_date, grantor_party, grantee_party
            FROM index_documents
            WHERE {where_clause}
            ORDER BY {QUEUE_ORDER}
            LIMIT %s
        """
        params.append(limit)

        cursor.execute(query, params)
        results = cursor.fetchall()

        if results:
            last = results[-1]
            priority = 99 if last['download_priority'] is None else last['download_priority']
            self.cursor_position = [priority, last['book'], last['page'], last['id']]
            self.fetched_count += len(results)
            logger.info(f"Fetched {len(results)} documents (last: Book {last['book']}, Page {last['page']})")
        else:
            logger.info("No more documents in queue")

        cursor.close()
        return [dict(row) for row in results]

    def mark_in_progress(self, doc_id: int) -> bool:
        """
        Mark document as in_progress.

        Args:
            doc_id: Document ID

        Returns:
            True if successful
        """
        cursor = self.conn.cursor()

        try:
            cursor.execute("""
                UPDATE index_documents
                SET download_status = 'in_progress',
                    download_attempts = download_attempts + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            """, (doc_id,))

            self.conn.commit()
            return True

        except psycopg2.Error as e:
            self.conn.rollback()
            logger.error(f"Error marking doc {doc_id} as in_progress: {e}")
            return False
        finally:
            cursor.close()

    def mark_completed(self, doc_id: int, gcs_path: str, file_size_bytes: int = None,
                      checksum: str = None, actual_book: int = None, actual_page: int = None,
                      book_page_mismatch: bool = False) -> bool:
        """
        Mark document as successfully downloaded.

        Args:
            doc_id: Document ID
            gcs_path: Path to file in Google Cloud Storage
            file_size_bytes: File size in bytes (optional)
            checksum: File checksum (optional)
            actual_book: Actual book number from document (optional)
            actual_page: Actual page number from document (optional)
            book_page_mismatch: True if book/page differs from index (optional)

        Returns:
            True if successful
        """
        cursor = self.conn.cursor()

        try:
            cursor.execute("""
                UPDATE index_documents
                SET download_status = 'completed',
                    downloaded_at = CURRENT_TIMESTAMP,
                    gcs_path = %s,
                    actual_book = %s,
                    actual_page = %s,
                    book_page_mismatch = %s,
                    download_error = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            """, (gcs_path, actual_book, actual_page, book_page_mismatch, doc_id))

            self.conn.commit()
            return True

        except psycopg2.Error as e:
            self.conn.rollback()
            logger.error(f"Error marking doc {doc_id} as completed: {e}")
            return False
        finally:
            cursor.close()

    def mark_failed(self, doc_id: int, error_message: str, retry: bool = True) -> bool:
        """
        Mark document download as failed.

        Args:
            doc_id: Document ID
            error_message: Error description
            retry: If True, set status to 'pending' for retry; else 'failed'

        Returns:
            True if successful
        """
        cursor = self.conn.cursor()

        try:
            cursor.execute("SELECT download_attempts FROM index_documents WHERE id = %s", (doc_id,))
            row = cursor.fetchone()
            if not row:
                return False

            attempts = row[0]
            if retry and attempts < DEFAULT_MAX_ATTEMPTS:
                status = 'pending'  # Will retry
                logger.info(f"Doc {doc_id} failed (attempt {attempts}/{DEFAULT_MAX_ATTEMPTS}), will retry")
            else:
                status = 'failed'  # Only the retry stage picks it up again
                logger.warning(f"Doc {doc_id} marked failed after {attempts} attempts")

            cursor.execute("""
                UPDATE index_documents
                SET download_status = %s,
                    download_error = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            """, (status, error_message[:500], doc_id))  # Truncate error message

            self.conn.commit()
            return True

        except psycopg2.Error as e:
            self.conn.rollback()
            logger.error(f"Error marking doc {doc_id} as failed: {e}")
            return False
        finally:
            cursor.close()

    def mark_skipped(self, doc_id: int, reason: str) -> bool:
        """
        Mark document as skipped (e.g., already exists, invalid data).

        Args:
            doc_id: Document ID
            reason: Skip reason

        Returns:
            True if successful
        """
        cursor = self.conn.cursor()

        try:
            cursor.execute("""
                UPDATE index_documents
                SET download_status = 'skipped',
                    download_error = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            """, (reason[:500], doc_id))

            self.conn.commit()
            return True

        except psycopg2.Error as e:
            self.conn.rollback()
            logger.error(f"Error marking doc {doc_id} as skipped: {e}")
            return False
        finally:
            cursor.close()

    def get_queue_statistics(self) -> Dict:
        """
        Get current queue statistics for this stage.
        Applies stage filters to show only documents relevant to this stage.

        Returns:
            Dictionary with queue stats
        """
        cursor = self.conn.cursor(cursor_factory=RealDictCursor)

        stats = {}

        # Get base filter clause (without status)
        base_filter, base_params = self._build_filter_where_clause(include_status=False)

        # Overall counts by status (filtered by stage)
        query = f"""
            SELECT download_status, COUNT(*) as count
            FROM index_documents
            WHERE {base_filter}
            GROUP BY download_status
        """
        cursor.execute(query, base_params)
        stats['by_status'] = {row['download_status']: row['count'] for row in cursor.fetchall()}

        # By priority for pending (filtered by stage)
        pending_filter, pending_params = self._build_filter_where_clause(include_status=True)
        query = f"""
            SELECT download_priority, COUNT(*) as count
            FROM index_documents
            WHERE {pending_filter}
            GROUP BY download_priority
            ORDER BY download_priority
        """
        cursor.execute(query, pending_params)
        stats['pending_by_priority'] = {row['download_priority']: row['count'] for row in cursor.fetchall()}
        stats['ready'] = sum(stats['pending_by_priority'].values())
        if self.config['limit']:
            stats['ready'] = min(stats['ready'], self.config['limit'])

        # By portal for pending (filtered by stage)
        query = f"""
            SELECT
                CASE
                    WHEN book < 238 THEN 'historical'
                    WHEN book >= 238 AND book < 3972 THEN 'mid'
                    ELSE 'new'
                END as portal,
                COUNT(*) as count
            FROM index_documents
            WHERE {pending_filter}
            GROUP BY portal
        """
        cursor.execute(query, pending_params)
        stats['pending_by_portal'] = {row['portal']: row['count'] for row in cursor.fetchall()}

        # Recent activity (last hour)
        cursor.execute("""
            SELECT
                download_status,
                COUNT(*) as count
            FROM index_documents
            WHERE updated_at > (CURRENT_TIMESTAMP - INTERVAL '1 hour')
            GROUP BY download_status
        """)
        stats['last_hour'] = {row['download_status']: row['count'] for row in cursor.fetchall()}

        # Error summary
        cursor.execute("""
            SELECT
                download_error,
                COUNT(*) as count
            FROM index_documents
            WHERE download_status = 'failed'
              AND download_error IS NOT NULL
            GROUP BY download_error
            ORDER BY count DESC
            LIMIT 10
        """)
        stats['top_errors'] = [{'error': row['download_error'], 'count': row['count']} for row in cursor.fetchall()]

        # Book/page mismatch statistics
        cursor.execute("""
            SELECT
                COUNT(*) FILTER (WHERE book_page_mismatch = TRUE) as mismatch_count,
                COUNT(*) FILTER (WHERE book_page_mismatch = FALSE) as match_count,
                COUNT(*) as total_validated
            FROM index_documents
            WHERE download_status = 'completed'
              AND actual_book IS NOT NULL
        """)
        mismatch_data = cursor.fetchone()
        stats['validation'] = {
            'total_validated': mismatch_data['total_validated'],
            'mismatches': mismatch_data['mismatch_count'],
            'matches': mismatch_data['match_count'],
            'mismatch_rate': (mismatch_data['mismatch_count'] / mismatch_data['total_validated'] * 100)
                if mismatch_data['total_validated'] > 0 else 0
        }

        cursor.close()
        return stats

    def save_checkpoint(self) -> Dict:
        """
        Save current progress as checkpoint.

        Returns:
            Checkpoint data
        """
        checkpoint = {
            'stage': self.stage,
            'timestamp': datetime.now().isoformat(),
            'cursor_position': self.cursor_position,
            'fetched_count': self.fetched_count,
            'statistics': self.get_queue_statistics()
        }

        logger.info(f"Checkpoint saved: position={self.cursor_position}")
        return checkpoint

    def load_checkpoint(self, checkpoint: Dict):
        """
        Resume from checkpoint.

        Args:
            checkpoint: Checkpoint data from save_checkpoint()
        """
        if checkpoint['stage'] != self.stage:
            logger.warning(f"Checkpoint stage mismatch: {checkpoint['stage']} != {self.stage}")

        # Checkpoints from before 2026-12 only hold an id, which was not a valid
        # position. Starting over is safe: finished documents aren't pending.
        self.cursor_position = checkpoint.get('cursor_position')
        self.fetched_count = checkpoint.get('fetched_count', 0)
        logger.info(f"Resumed from checkpoint: position={self.cursor_position}")

    def reset_in_progress_records(self) -> int:
        """
        Reset any records stuck in 'in_progress' status back to 'pending'.
        Useful for crash recovery.

        Returns:
            Number of records reset
        """
        cursor = self.conn.cursor()

        try:
            cursor.execute("""
                UPDATE index_documents
                SET download_status = 'pending',
                    updated_at = CURRENT_TIMESTAMP
                WHERE download_status = 'in_progress'
                  AND updated_at < (CURRENT_TIMESTAMP - INTERVAL '30 minutes')
            """)

            count = cursor.rowcount
            self.conn.commit()

            if count > 0:
                logger.info(f"Reset {count} stale 'in_progress' records to 'pending'")

            return count

        except psycopg2.Error as e:
            self.conn.rollback()
            logger.error(f"Error resetting in_progress records: {e}")
            return 0
        finally:
            cursor.close()

    def estimate_completion(self) -> Dict:
        """
        Estimate time to completion based on recent throughput.

        Returns:
            Dictionary with estimates
        """
        cursor = self.conn.cursor(cursor_factory=RealDictCursor)

        # Get pending count
        cursor.execute("""
            SELECT COUNT(*) as count
            FROM index_documents
            WHERE download_status = 'pending'
        """)
        pending = cursor.fetchone()['count']

        # Get throughput (last hour)
        cursor.execute("""
            SELECT COUNT(*) as count
            FROM index_documents
            WHERE download_status = 'completed'
              AND downloaded_at > (CURRENT_TIMESTAMP - INTERVAL '1 hour')
        """)
        last_hour = cursor.fetchone()['count']

        # Calculate estimates
        estimates = {
            'pending_documents': pending,
            'completed_last_hour': last_hour,
            'documents_per_hour': last_hour if last_hour > 0 else None,
            'estimated_hours_remaining': pending / last_hour if last_hour > 0 else None,
            'estimated_days_remaining': (pending / last_hour) / 24 if last_hour > 0 else None
        }

        cursor.close()
        return estimates
