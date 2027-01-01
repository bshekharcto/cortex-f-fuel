"""fuel-drain-guard: 4-Layer Physics-First, Self-Calibrating & Multi-Checkpoint Fuel Drain Alert Interceptor."""

from .adapters import (
    from_cognecto_event,
    from_omnicomm_chart_and_gps,
    parse_hardware_capability,
    parse_packets,
    parse_timestamp,
)
from .engine import DrainGuardEngine
from .http_service import create_server
from .layer1_physics import PhysicsConfig, evaluate_layer1_physics, haversine_m, measure_physics
from .layer2_gate import UnifiedDrainGate
from .layer3_scheduler import DEFAULT_CHECKPOINTS_MIN, DrainAlertScheduler
from .layer4_adaptive import AdaptiveNoiseCalibrator, evaluate_layer4b_hardware
from .models import (
    AlertState,
    CheckResult,
    DrainCandidate,
    FuelPacket,
    HardwareCapability,
    MachineNoiseProfile,
    PhysicsMetrics,
    RejectionReason,
    TrackedAlert,
)
from .storage import (
    InMemoryStore,
    SQLiteStore,
    StateStore,
    deserialize_tracked_alert,
    serialize_tracked_alert,
)

__version__ = "1.0.0"

__all__ = [
    "AdaptiveNoiseCalibrator",
    "AlertState",
    "CheckResult",
    "DEFAULT_CHECKPOINTS_MIN",
    "DrainAlertScheduler",
    "DrainCandidate",
    "DrainGuardEngine",
    "FuelPacket",
    "HardwareCapability",
    "InMemoryStore",
    "MachineNoiseProfile",
    "PhysicsConfig",
    "PhysicsMetrics",
    "RejectionReason",
    "SQLiteStore",
    "StateStore",
    "TrackedAlert",
    "UnifiedDrainGate",
    "create_server",
    "deserialize_tracked_alert",
    "evaluate_layer1_physics",
    "evaluate_layer4b_hardware",
    "from_cognecto_event",
    "from_omnicomm_chart_and_gps",
    "haversine_m",
    "measure_physics",
    "parse_hardware_capability",
    "parse_packets",
    "parse_timestamp",
    "serialize_tracked_alert",
]
