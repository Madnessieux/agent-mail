"""Agent Mail : point d'entrée.

  python -m mail.main --dry-run   détection et filtre seulement (aucun modèle, aucun brouillon, aucun Discord)
  python -m mail.main             mode réel : tri, brouillons, Discord
"""

import argparse
import logging
import time

from . import config
from .gmail_client import Gmail
from .pipeline import next_batch, process
from .state import State

log = logging.getLogger("agent-mail")


def run_dry(state: State, once: bool) -> None:
    gmail = Gmail()
    while True:
        try:
            batch = next_batch(gmail, state)
            for mid in batch:
                process(gmail, None, state, mid, dry_run=True)
            if batch:
                log.info("Passage terminé : %d examiné(s)", len(batch))
        except Exception:
            log.exception("Erreur pendant le passage, nouvel essai au prochain intervalle")
        if once:
            return
        time.sleep(config.POLL_SECONDS)


def main() -> None:
    parser = argparse.ArgumentParser(description="Agent Mail")
    parser.add_argument("--dry-run", action="store_true", help="aucun modèle, aucun brouillon, aucun message")
    parser.add_argument("--once", action="store_true", help="dry-run : un seul passage, puis arrêt")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    for noisy in ("discord", "googleapiclient", "httpx", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    if args.dry_run:
        state = State(config.DATA_DIR / "state-dryrun.db")
        log.info("Agent Mail démarré (DRY-RUN), vérification toutes les %d s, %d mail(s) déjà en mémoire", config.POLL_SECONDS, state.count())
        run_dry(state, args.once)
        return

    missing = config.missing_for_live()
    if missing:
        raise SystemExit(f"Réglages manquants dans .env : {', '.join(missing)}")
    from .bot import run  # importé seulement en mode réel

    state = State(config.DATA_DIR / "state.db")
    log.info(
        "Agent Mail démarré (réel), vérification toutes les %d s, budget %.2f $/jour, tri %s, rédaction %s",
        config.POLL_SECONDS, config.DAILY_BUDGET_USD, config.MODEL_TRIAGE, config.MODEL_DRAFT,
    )
    run(state)


if __name__ == "__main__":
    main()
