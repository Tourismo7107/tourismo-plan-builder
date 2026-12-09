FROM python:3.12-slim
WORKDIR /app
COPY tc_plan_builder.py /app/
ENV PYTHONUNBUFFERED=1 STATE_DIR=/var/data/plan-builder-state
EXPOSE 10000
CMD ["python3", "/app/tc_plan_builder.py", "serve"]
