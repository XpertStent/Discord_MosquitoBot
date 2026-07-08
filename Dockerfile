FROM python:3.12-alpine

COPY run.sh /run.sh
COPY bot.py /bot.py

RUN chmod +x /run.sh

CMD ["/run.sh"]
