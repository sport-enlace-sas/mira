"""Progressive source allowances within a single pinned finding investigation."""

from dataclasses import dataclass

MAX_DYNAMIC_PAGES = 24
MAX_DYNAMIC_LOOKUPS = 12


@dataclass
class InvestigationBudget:
    page_limit: int | None
    lookup_limit: int
    dynamic: bool
    pages: int = 0

    @property
    def exhausted(self) -> bool:
        return self.page_limit is not None and self.pages >= self.page_limit

    def record_page(self, units: int, *, lookup: int = 0) -> None:
        """Count only graded pages containing new pinned lines or contiguous fragments.

        A long unit earns one more page at a time. Multiple related units can
        open a larger window. A search must itself deliver new evidence to
        earn another question. Replaying the same ordered pages reconstructs
        the same limits, independently of provider calls or worker turns.
        """
        self.pages += 1
        if not self.dynamic:
            return
        if self.page_limit is not None and self.pages == self.page_limit:
            extension = max(1, min(units, 4))
            self.page_limit = min(MAX_DYNAMIC_PAGES, self.page_limit + extension)
        if lookup and lookup == self.lookup_limit:
            self.lookup_limit = min(MAX_DYNAMIC_LOOKUPS, self.lookup_limit + 1)
