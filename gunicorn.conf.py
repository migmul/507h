# Journal d'accès sans ligne de requête (%r) ni Referer (%f) : les anciens
# liens d'e-mail peuvent contenir ?token=... dans ces deux champs.
# Les atomes conservés sont ceux du format Gunicorn par défaut.
access_log_format = '%(h)s %(l)s %(u)s %(t)s %(s)s %(b)s "%(a)s"'
