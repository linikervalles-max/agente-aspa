# Leitor do Conexao: servico separado do agente, com Chromium.
# No Railway: novo servico a partir deste repositorio, Root Directory = leitor
FROM mcr.microsoft.com/playwright/python:v1.49.0-noble
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py .
CMD ["python", "-u", "leitor.py"]
