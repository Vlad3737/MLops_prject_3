FROM python:3.12.8-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 FASTEMBED_CACHE=/models PROJECT_ROOT=/srv DATA_DIR=/srv/data
WORKDIR /srv

COPY app/requirements.lock /tmp/requirements.lock
RUN pip install -r /tmp/requirements.lock

# модель эмбеддингов скачивается при сборке: в рантайме и в тестах сеть не нужна
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2', cache_dir='/models')"

COPY app/support_agent /srv/support_agent
COPY app/tests /srv/tests
COPY app/pytest.ini /srv/pytest.ini
COPY configs /srv/configs
COPY prompts /srv/prompts
COPY data /srv/data

ARG CODE_VERSION=dev
ENV CODE_VERSION=${CODE_VERSION}
EXPOSE 8080
CMD ["uvicorn", "support_agent.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080"]
