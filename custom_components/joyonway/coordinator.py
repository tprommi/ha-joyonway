"""Data update coordinator for Joyonway spa integration.

Maintains a persistent TCP connection to the RS485 bridge, continuously
parsing broadcast frames. Commands are sent on the same socket.
Reconnects automatically with exponential backoff on any error.

Includes an IntentQueue that coalesces rapid user actions, prevents bus
contention, and automatically cancels reverted intents.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

fron¸ã[h‘éì¶»§q«^t°ê[™X]HHš[ˆˆKˆ™š[\—ÜÛİ—Üİ\ˆÈ›˜[YHˆ‘š[˜][ÛˆÜ°ê[™X]Hˆ0êX]ˆKˆ™š[\—ÜÛİ—Ù[™ˆÈ›˜[YHˆ‘š[˜][ÛˆÜ°ê[™X]Hˆš[ˆˆBˆKˆ˜Û[X]HˆÂˆ\›[Üİ]ˆÈ›˜[YHˆ•\›[Üİ]ˆBˆKˆ›YÚˆÂˆ›YÚˆÂˆ›˜[YHˆ“[Zpê™H‹ˆœİ]WØ]šX]\ÈˆÂˆ™Y™™XİˆÂˆ›˜[YHˆ‘Y™™]‹ˆœİ]HˆÂˆ˜]]Èˆ]]ÛX]\]YH‹ˆœ™Yˆ”›İYÙH‹ˆ™Ü™Y[ˆˆ•™\‹ˆY[İÈˆ’˜][™H‹ˆ˜›YHˆ›]H‹ˆœ\œHˆ•š[Û]‹ˆ˜ŞX[ˆˆŞX[ˆ‹ˆÚ]Hˆ›[˜È‚ˆBˆBˆBˆBˆBˆKˆ™^Ù\[ÛœÈˆÂˆ›X[X[ÚX][™×Ù\ØX›YˆÂˆ›Y\ÜØYÙHˆ’[\ÜÜÚX›HH[ÙYšY\ˆH[ÙHÕÈÜœÜ]YHHÚ]Y™˜YÙHX[Y[\İ0ê\ØXİ]°êKˆ™]Z[^ˆ	ØX›Ü™Xİ]™\ˆ	Ú[\œ\]\ˆ	ĞÚ]Y™˜YÙHX[Y[	È[œÈHÙXİ[ÛˆHÛÛ™šYİ\˜][ÛˆH	Ø\\™Z[ˆ‚ˆBˆBŸB