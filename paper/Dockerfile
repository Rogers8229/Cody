# freqtrade + Cody, for paper trading the Gambler. Build context is the repo root.
FROM freqtradeorg/freqtrade:stable
COPY --chown=ftuser:ftuser src /cody/src
COPY --chown=ftuser:ftuser config /cody/config
# Cody is pure Python and needs only PyYAML. The freqtrade image normally has
# it already (through optuna); install it only if it is missing.
RUN python -c "import yaml" 2>/dev/null || pip install --user --no-cache-dir pyyaml
ENV PYTHONPATH=/cody/src \
    CODY_CONFIG=/cody/config/exchange.yaml
# Fail the build, not the bot, if Cody or its settings cannot load.
RUN python -c "from cody.config import Config; \
import cody.signals, cody.integrations.ohlcv_features, talib; \
[Config.load(f'/cody/config/{n}.yaml') for n in ('exchange', 'default')]; \
print('cody ok')"
