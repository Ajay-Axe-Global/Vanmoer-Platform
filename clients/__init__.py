"""
TASK_REGISTRY — single source of truth for every client task blueprint.

To add a new client/task:
  1. Create clients/<client_slug>/<task_slug>/task.py (BaseTask subclass + Blueprint `bp`)
  2. Import its `bp` here and append it to TASK_REGISTRY
That's it — main.py and routes/__init__.py never need to change.
"""
from clients.sabic.inbound.task import bp as sabic_inbound_bp
from clients.carpenter.inbound.task import bp as carpenter_inbound_bp
from clients.carpenter.outbound.task import bp as carpenter_outbound_bp
from clients.sabic.outbound.task import bp as sabic_outbound_bp
from clients.vinmar.inbound.task import bp as vinmar_inbound_bp
from clients.vinmar.outbound.task import bp as vinmar_outbound_bp
from clients.emvia.inbound.task import bp as emvia_inbound_bp
from clients.continental.inbound.task import bp as continental_inbound_bp
from clients.swiss.inbound.task import bp as swiss_inbound_bp
from clients.hanwha.inbound.task import bp as hanwha_inbound_bp
from clients.vmr.inbound.task import bp as vmr_inbound_bp
from clients.sunrise.inbound.task import bp as sunrise_inbound_bp
from clients.edf.inbound.task import bp as edf_inbound_bp
from clients.taewoong.inbound.task import bp as taewoong_inbound_bp
from clients.sealogs.inbound.task import bp as sealogs_inbound_bp
from clients.braskem.inbound.task import bp as braskem_inbound_bp

TASK_REGISTRY = [
    sabic_outbound_bp,
    sabic_inbound_bp,
    carpenter_inbound_bp,
    carpenter_outbound_bp,
    vinmar_inbound_bp,
    vinmar_outbound_bp,
    emvia_inbound_bp,
    continental_inbound_bp,
    swiss_inbound_bp,
    hanwha_inbound_bp,
    vmr_inbound_bp,
    sunrise_inbound_bp,
    edf_inbound_bp,
    taewoong_inbound_bp,
    sealogs_inbound_bp,
    braskem_inbound_bp,
]
