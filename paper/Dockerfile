# freqtrade + Cody, for paper trading the Gambler. Build context is the repo root.
FROM freqtradeorg/freqtrade:stable
COPY --chown=ftuser:ftuser src /cody/src
COPY --chown=ftuser:ftuser config /cody/config
# Cody is pure Python and needs only PyYAML, which this image already has, so
# it goes on the path instead of being pip-installed: the build needs no network.
ENV PYTHONPATH=/cody/src \
    CODY_CONFIG=/cody/config/default.yaml
RUN python -c "import cody.signals, cody.integrations.ohlcv_features; print('cody ok')"
