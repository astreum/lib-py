from typing import List, NamedTuple, Optional, Tuple


class TerminalCell(NamedTuple):
    """Immutable character cell with optional 24-bit RGB colors and bold."""

    char: str
    fg: Optional[Tuple[int, int, int]]
    bg: Optional[Tuple[int, int, int]]
    bold: bool


def _blank_cell() -> TerminalCell:
    return TerminalCell(" ", None, None, False)


def _new_grid(rows: int, cols: int) -> List[List[TerminalCell]]:
    return [[_blank_cell() for _ in range(cols)] for _ in range(rows)]


def _validate_dimension(name: str, value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _normalize_color(value) -> Optional[Tuple[int, int, int]]:
    if value is None:
        return None
    if not isinstance(value, tuple):
        raise TypeError("color must be an RGB tuple or None")
    if len(value) != 3:
        raise ValueError("color must have three components")
    for component in value:
        if isinstance(component, bool) or not isinstance(component, int):
            raise TypeError("color components must be integers")
        if component < 0 or component > 255:
            raise ValueError("color components must be in 0..255")
    return (value[0], value[1], value[2])


class TerminalBuffer:
    """Host-sampled character grid with independent character and style fields.

    The grid is a single buffer. The app actor is the only writer and the
    host is the only reader; reads and writes are lock-free and cells are
    immutable so each sampled cell value is coherent. `write` replaces only
    characters and preserves each cell's existing style; `style` replaces
    only the style of one cell and preserves its existing character. No
    current/default style state is cached on the buffer.
    """

    def __init__(self, rows: int, cols: int):
        self.rows = _validate_dimension("rows", rows)
        self.cols = _validate_dimension("cols", cols)
        self.grid = _new_grid(self.rows, self.cols)
        self._mutation_count: int = 0

    @property
    def mutation_count(self) -> int:
        return self._mutation_count

    def write(self, text: str, row: int, col: int) -> None:
        if 0 <= row < self.rows:
            length = len(text)
            if length > 0:
                start = -col if col < 0 else 0
                end = self.cols - col
                if end > length:
                    end = length
                if start < end:
                    row_cells = self.grid[row]
                    for index in range(start, end):
                        old_cell = row_cells[col + index]
                        row_cells[col + index] = TerminalCell(
                            text[index], old_cell.fg, old_cell.bg, old_cell.bold
                        )
        self._mutation_count += 1

    def style(
        self,
        row: int,
        col: int,
        fg: Optional[Tuple[int, int, int]],
        bg: Optional[Tuple[int, int, int]],
        bold: bool,
    ) -> None:
        foreground = _normalize_color(fg)
        background = _normalize_color(bg)
        if not isinstance(bold, bool):
            raise TypeError("bold must be a bool")
        if 0 <= row < self.rows and 0 <= col < self.cols:
            old_cell = self.grid[row][col]
            self.grid[row][col] = TerminalCell(
                old_cell.char, foreground, background, bold
            )
        self._mutation_count += 1

    def clear(self) -> None:
        self.grid = _new_grid(self.rows, self.cols)
        self._mutation_count += 1

    def snapshot(self) -> Tuple[Tuple[TerminalCell, ...], ...]:
        return tuple(tuple(row) for row in self.grid)
