from dataclasses import dataclass, field


@dataclass(frozen=True)
class EntityRecord:
    name: str
    kind: str
    source_path: str
    start_line: int = 0
    end_line: int = 0
    signature: str = ""
    detail: str = ""


@dataclass(frozen=True)
class EdgeRecord:
    source: str
    relation: str
    target: str
    source_path: str
    line: int = 0
    confidence: str = "heuristic"
    target_path: str = ""
    detail: str = ""


@dataclass(frozen=True)
class InventoryItemRecord:
    platform: str          # gke | vm | pubsub | oracle
    item_type: str         # e.g. Deployment, systemd_service, pubsub_subscription, oracle_package
    name: str
    source_path: str
    namespace_or_schema: str = ""
    start_line: int = 0
    attributes: str = "{}"  # JSON-encoded structured attributes


@dataclass
class ExtractionResult:
    entities: list[EntityRecord] = field(default_factory=list)
    edges: list[EdgeRecord] = field(default_factory=list)
    inventory_items: list[InventoryItemRecord] = field(default_factory=list)

    def merge(self, other: "ExtractionResult") -> "ExtractionResult":
        self.entities.extend(other.entities)
        self.edges.extend(other.edges)
        self.inventory_items.extend(other.inventory_items)
        return self

    def deduplicate(self) -> "ExtractionResult":
        seen_ent: set[tuple[str, str, str, int]] = set()
        unique_ents: list[EntityRecord] = []
        for ent in self.entities:
            key = (ent.name, ent.kind, ent.source_path, ent.start_line)
            if key not in seen_ent:
                seen_ent.add(key)
                unique_ents.append(ent)

        seen_edge: set[tuple[str, str, str, str, int]] = set()
        unique_edges: list[EdgeRecord] = []
        for edge in self.edges:
            if not edge.source or not edge.target:
                continue
            key = (edge.source, edge.relation, edge.target, edge.source_path, edge.line)
            if key not in seen_edge:
                seen_edge.add(key)
                unique_edges.append(edge)

        seen_inv: set[tuple[str, str, str, str, str]] = set()
        unique_inv: list[InventoryItemRecord] = []
        for item in self.inventory_items:
            key = (item.platform, item.item_type, item.name, item.namespace_or_schema, item.source_path)
            if key not in seen_inv:
                seen_inv.add(key)
                unique_inv.append(item)

        return ExtractionResult(
            entities=unique_ents,
            edges=unique_edges,
            inventory_items=unique_inv,
        )
