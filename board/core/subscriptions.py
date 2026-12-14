"""Queues shared by state writers and the page update feed."""
import queue

listeners: list[queue.Queue[str]] = []
