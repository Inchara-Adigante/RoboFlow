"""
The warehouse floor as a grid.

Layouts are plain text, one character per cell (see layouts/small.txt):

    .  floor          #  storage rack      X  wall or pillar
    P  packing station (P1, P2, ... in reading order)
    C  charging dock   (CH1, CH2, ...)

Cells are (row, col) tuples with (0, 0) at the top left. Robots move one cell at a time up, down, left or right.
Racks and walls are never passable. Racks are named like spreadsheet cells (column letter + row number, "B2"),
and a robot picks from a rack's *pick face*: a free floor cell next to it.
"""
from collections.abc import Iterator
from pathlib import Path

Cell = tuple[int, int]

FLOOR, RACK, WALL, PACKING, CHARGER = ".", "#", "X", "P", "C"
LEGEND = {FLOOR, RACK, WALL, PACKING, CHARGER}
BLOCKING = {RACK, WALL}
STEPS = ((-1, 0), (1, 0), (0, -1), (0, 1))          # up, down, left, right


class LayoutError(ValueError):
    pass


def column_name(col: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA (spreadsheet style)."""
    name = ""
    col += 1
    while col:
        col, rem = divmod(col - 1, 26)
        name = chr(65 + rem) + name
    return name


class Warehouse:
    def __init__(self, rows: list[str]):
        rows = [r.rstrip("\n") for r in rows if r.strip()]
        if not rows:
            raise LayoutError("the layout is empty")
        width = len(rows[0])
        for i, row in enumerate(rows):
            if len(row) != width:
                raise LayoutError(f"row {i} has {len(row)} cells, expected {width}")
            bad = set(row) - LEGEND
            if bad:
                raise LayoutError(f"row {i} has unknown cell type(s) {sorted(bad)}")
        self.rows = rows
        self.height, self.width = len(rows), width
        self.obstacles: set[Cell] = set()          # temporary: a dropped box, a cleaning crew...

        self.racks: dict[str, Cell] = {}
        self.packing: dict[str, Cell] = {}
        self.chargers: dict[str, Cell] = {}
        for r, row in enumerate(rows):
            for c, ch in enumerate(row):
                if ch == RACK:
                    self.racks[f"{column_name(c)}{r + 1}"] = (r, c)
                elif ch == PACKING:
                    self.packing[f"P{len(self.packing) + 1}"] = (r, c)
                elif ch == CHARGER:
                    self.chargers[f"CH{len(self.chargers) + 1}"] = (r, c)
        if not self.packing:
            raise LayoutError("a warehouse needs at least one packing station (P)")
        # A rack in column P or CH could get the same name as a station or charger ("P2", "CH3"); names must be
        # unambiguous, or "go to P2" could send a robot to the wrong place.
        clash = sorted(set(self.racks) & (set(self.packing) | set(self.chargers)))
        if clash:
            raise LayoutError(f"rack names clash with station or charger names: {clash}")
        unreachable = [rid for rid in self.racks if not self.pick_faces(rid)]
        if unreachable:
            raise LayoutError(f"racks with no free cell next to them can never be picked: {unreachable[:5]}")

    @classmethod
    def from_text(cls, text: str) -> "Warehouse":
        # Lines starting with "# " are comments. Spaces are never valid cells, so a real row can't start that way.
        return cls([line for line in text.splitlines() if not line.startswith("# ")])

    @classmethod
    def from_file(cls, path: str | Path) -> "Warehouse":
        return cls.from_text(Path(path).read_text())

    # ---------------------------------------------------------------- cells
    def in_bounds(self, cell: Cell) -> bool:
        r, c = cell
        return 0 <= r < self.height and 0 <= c < self.width

    def kind(self, cell: Cell) -> str:
        return self.rows[cell[0]][cell[1]]

    def is_free(self, cell: Cell) -> bool:
        """A robot may stand here: inside the warehouse, not a rack or wall, not temporarily blocked."""
        return self.in_bounds(cell) and self.kind(cell) not in BLOCKING and cell not in self.obstacles

    def neighbors(self, cell: Cell) -> Iterator[Cell]:
        r, c = cell
        for dr, dc in STEPS:
            nxt = (r + dr, c + dc)
            if self.is_free(nxt):
                yield nxt

    def free_cells(self) -> list[Cell]:
        return [(r, c) for r in range(self.height) for c in range(self.width) if self.is_free((r, c))]

    # ---------------------------------------------------------------- places
    def pick_faces(self, rack_id: str) -> list[Cell]:
        r, c = self.racks[rack_id]
        return [(r + dr, c + dc) for dr, dc in STEPS if self.is_free((r + dr, c + dc))]

    def pick_face(self, rack_id: str) -> Cell:
        """The aisle cell a robot drives to in order to pick from this rack."""
        faces = self.pick_faces(rack_id.upper())
        if not faces:
            raise LayoutError(f"rack {rack_id} is blocked on every side")
        return faces[0]

    def locate(self, name: str) -> Cell:
        """Where a robot goes for a named place: a station or charger cell, or the first pick face of a rack."""
        name = name.upper()
        for places in (self.packing, self.chargers):
            if name in places:
                return places[name]
        if name in self.racks:
            faces = self.pick_faces(name)
            if not faces:
                raise LayoutError(f"rack {name} is blocked on every side")
            return faces[0]
        raise KeyError(f"no place called {name!r}")

    # ---------------------------------------------------------------- temporary obstacles
    def block(self, cell: Cell) -> None:
        if not self.in_bounds(cell) or self.kind(cell) != FLOOR:
            raise LayoutError(f"only floor cells can be blocked, not {cell}")
        self.obstacles.add(cell)

    def unblock(self, cell: Cell) -> None:
        self.obstacles.discard(cell)

    # ---------------------------------------------------------------- display
    def render(self, path: list[Cell] | None = None) -> str:
        """Text picture of the floor; a path is drawn with * (S = start, G = goal), obstacles with !."""
        grid = [list(row) for row in self.rows]
        for r, c in self.obstacles:
            grid[r][c] = "!"
        for r, c in path or []:
            grid[r][c] = "*"
        if path:
            grid[path[0][0]][path[0][1]], grid[path[-1][0]][path[-1][1]] = "S", "G"
        return "\n".join("".join(row) for row in grid)
