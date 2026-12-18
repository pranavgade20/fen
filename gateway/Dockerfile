FROM mitmproxy/mitmproxy:12.2.3
COPY --from=slack_policy slack-reads.json /images/slack-reads.json
COPY gateway.py llm.py /app/
COPY health.py /app/health.py
USER 1000:1000
ENTRYPOINT ["mitmdump"]
CMD ["--mode", "regular@8080", "--mode", "reverse:https://api.openai.com@8081", "--set", "confdir=/ca", "--set", "connection_strategy=lazy", "--set", "upstream_cert=false", "--set", "ssl_verify_upstream_trusted_ca=/trust/bundle.pem", "--set", "rawtcp=false", "--set", "http3=false", "--set", "flow_detail=0", "--set", "termlog_verbosity=error", "-s", "/app/gateway.py"]
