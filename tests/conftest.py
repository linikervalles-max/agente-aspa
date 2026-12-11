import os

# Os testes comparam textos exatos: o aviso de privacidade é testado à parte.
os.environ.setdefault("AGENTE_AVISO_PRIVACIDADE", "")
