"""Read-only supplier catalog monitor for a temporary website deployment."""

import asyncio
import logging

from app.services.supplier_orders import run_supplier_catalog_monitor


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_supplier_catalog_monitor())
