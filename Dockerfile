FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml ./
COPY src ./src
COPY skills/approvals/references/cards.md ./skills/approvals/references/cards.md

RUN pip install --no-cache-dir . \
    && useradd --create-home --shell /usr/sbin/nologin approvals \
    && mkdir -p /home/approvals/.approvals \
    && chown -R approvals:approvals /home/approvals

USER approvals

EXPOSE 8790

ENTRYPOINT ["approvals"]
CMD ["listen"]
