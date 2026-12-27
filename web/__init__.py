"""Webová aplikácia (Flask) rozdelená podľa oblastí; vstupný bod je app.py.

Trasy sa registrujú priamo na web.core.app (bez blueprintov), názvy endpointov sú názvy funkcií.
Nový modul s trasami treba importovať v app.py, inak jeho stránky nebudú existovať.
"""
