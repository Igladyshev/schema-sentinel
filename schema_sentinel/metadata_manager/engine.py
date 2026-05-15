import logging as log
import os
from abc import ABC, abstractmethod
from configparser import ConfigParser

import pandas as pd
import snowflake.connector
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization
from snowflake.snowpark import DataFrame, Session
from sqlalchemy import MetaData, create_engine, text
from sqlalchemy.engine import Engine

from .enums import ConnectMode


class DBEngineStrategy(ABC):
    engine = None
    conn = None
    metadata: MetaData = None
    connect_mode = ConnectMode.SSO.value
    env: str = "dev"
    url: str = None

    def __init__(self, config: dict, env: str = "dev", read_only: bool = False):
        self.read_only = read_only
        self.account = config.get("account")
        self.user = config.get("username")
        self.warehouse = config.get("warehouse")
        self.database = config.get("database")
        self.role = config.get("role")
        self.engine = None
        self.default_schema = config.get("schema")
        self.env = env

    @abstractmethod
    def get_engine(self):
        pass

    @abstractmethod
    def get_conn(self):
        pass

    @abstractmethod
    def close(self):
        pass

    def __del__(self):
        self.close()

    @abstractmethod
    def execute(self, statement, parameters=None, columns=None, schema=None):
        pass

    def decode_private_key(self, password):
        p_key = serialization.load_pem_private_key(
            self.private_key, password=password.encode(), backend=default_backend()
        )

        pkb = p_key.private_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )

        return pkb


class SqLiteAqlAlchemyEngine(DBEngineStrategy):
    metadata: MetaData = None
    engine: Engine = None
    url: str = None

    def __int__(self, config: dict, env: str, url: str):
        self.url = url
        config["url"] = url
        super().__init__(env=None, config=config)

    def get_engine(self):
        if self.engine is None:
            self.engine = create_engine(url=self.url)
        return self.engine

    def close(self):
        if self.engine:
            self.engine.dispose()

    def execute(self, statement, parameters=None, columns=None, schema=None):
        log.debug(f"statement=[{statement}]")
        conn = self.get_conn()

        if not columns:
            if parameters is not None:
                conn.execute(text(statement), parameters)
            else:
                conn.execute(text(statement))
            return True, None

        if parameters is not None:
            results = pd.read_sql(sql=text(statement), con=conn, params=parameters)
        else:
            results = pd.read_sql(sql=text(statement), con=conn)

        return True, results

    def get_conn(self):
        return self.get_engine()


class SfAlchemyEngine(DBEngineStrategy):
    snowflake.connector.paramstyle = "numeric"
    session: Session = None

    def get_conn(self):
        return self.get_session()

    def get_engine(self):
        return super().get_engine()

    def get_session(self, get_new=False):
        conn_params = {
            "account": self.account,
            "user": self.user,
            "database": self.database,
            "schema": self.default_schema,
            "warehouse": self.warehouse,
            "role": self.role,
            "authenticator": "EXTERNALBROWSER"
        }

        private_key_file_path = os.environ.get("SNOWFLAKE_PRIVATE_KEY_FILE")
        if private_key_file_path:
            conn_params["authenticator"] = "SNOWFLAKE_JWT"
            conn_params["private_key_file"] = private_key_file_path
            conn_params["private_key_file_pwd"] = os.environ.get("PRIVATE_KEY_PASSPHRASE")

        session_configs = Session.builder.configs(conn_params)
        if not get_new:
            session = session_configs.getOrCreate()
        else:
            session = session_configs.create()

        return session

    def close(self):
        if self.session is not None:
            self.session.close()

    def execute(self, statement, parameters=None, columns=None, schema=None):
        log.debug(f"statement=[{statement}]")
        session: Session = self.get_session()
        if schema is not None:
            # Properly quote schema identifier - escape quotes by doubling them (SQL standard)
            safe_schema = schema.replace('"', '""')
            session.sql(f'USE SCHEMA "{safe_schema}"').collect()

        if columns is None:
            if parameters is not None:
                session.sql(text(statement), parameters).collect()
            else:
                session.sql(statement).collect()
            return True, None

        results_df: DataFrame = None
        results_df = session.sql(statement, params=parameters)

        return True, results_df.to_pandas()


def get_config_dict(
    config: ConfigParser,
    *,
    password: str = None,
    connect_mode: int = ConnectMode.SSO.value,
    user: str = None,
    cache_column_metadata=False,
):
    db_section = "DB_CONNECTION"
    config_map = {
        "account": config.get(db_section, "account"),
        "warehouse": config.get(db_section, "warehouse"),
        "user": user,
        "database": config.get(db_section, "database"),
        "role": config.get(db_section, "role"),
        "schema": config.get(db_section, "schema"),
        "connect_mode": connect_mode,
        "cache_column_metadata": cache_column_metadata,
        "timezone": "America/Los_Angeles",
    }
    if connect_mode == ConnectMode.PWD.value:
        config_map["password"] = password
    elif connect_mode == ConnectMode.KEY_PAIR.value:
        config_map["private_key_file"] = os.environ.get("SNOWFLAKE_PRIVATE_KEY_FILE")
        config_map["private_key_passphrase"] = os.environ.get("PRIVATE_KEY_PASSPHRASE")

    return config_map
