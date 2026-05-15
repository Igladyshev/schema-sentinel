import base64
from configparser import ConfigParser
import getpass
import logging as log
import os
import warnings

from alembic.ddl import DefaultImpl
from sqlalchemy import and_
from sqlalchemy.dialects import registry
from sqlalchemy.orm import sessionmaker
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.backends import default_backend
from schema_sentinel.config import get_config as get_config_manager
from schema_sentinel.metadata_manager.engine import SfAlchemyEngine, SqLiteAqlAlchemyEngine, get_config_dict
from schema_sentinel.metadata_manager.enums import ConnectMode, Environment
from schema_sentinel.metadata_manager.model.database import Database
from schema_sentinel.metadata_manager.utils import get_config
from schema_sentinel.yaml_comparator import YAMLComparator

# Initialize configuration manager
_config = get_config_manager()

# Backward compatibility - deprecated
# These module-level variables are maintained for backward compatibility
# but will be removed in a future version.
PROJECT_NAME = _config.paths.project_name
TEMP_DIR = str(_config.paths.temp_dir)
LOG_FILE = str(_config.logging.file)
LOG_LEVEL = _config.logging.level
PROJECT_HOME = str(_config.paths.project_home)
RESOURCES_PATH = str(_config.paths.resources_dir)
META_DB_PATH = str(_config.paths.meta_db_dir)

# Configure logging using config manager settings
log.basicConfig(
    level=_config.logging.level,
    format=_config.logging.format,
    handlers=[log.FileHandler(str(_config.logging.file)), log.StreamHandler()],
)


class SqLiteImpl(DefaultImpl):
    __dialect__ = "sqlite"


class SnowflakeImpl(DefaultImpl):
    __dialect__ = "snowflake"


def get_metadata_engine(metadata_db: str) -> SqLiteAqlAlchemyEngine:
    url = f"sqlite:///{META_DB_PATH}/{metadata_db}"
    sqlite_engine = SqLiteAqlAlchemyEngine(env=None, config={"database": metadata_db, "user": get_user(), "url": url})
    sqlite_engine.url = url
    engine = sqlite_engine.get_engine()
    return engine

def get_pkb_direct():
    """
    Get private key bytes for Snowflake authentication.

    Attempts to fetch the private key from AWS Secrets Manager first.
    If that fails, falls back to local private key file using environment
    variables SNOWFLAKE_PRIVATE_KEY_FILE and PRIVATE_KEY_PASSPHRASE.

    Args:
        secret_name: The name of the secret in AWS Secrets Manager.

    Returns:
        Private key bytes in DER format for Snowflake authentication.

    Raises:
        ValueError: If neither AWS secret nor local key file is available.
    """
    private_key_file = os.environ.get("SNOWFLAKE_PRIVATE_KEY_FILE")
    password = os.environ.get("PRIVATE_KEY_PASSPHRASE", "")

    if not private_key_file:
        raise ValueError(
            "Could not fetch secret from AWS and SNOWFLAKE_PRIVATE_KEY_FILE "
            "environment variable is not set"
        )

    return decode_private_key(private_key_file, password)


def decode_private_key(private_key_file, password):
    with open(private_key_file, "rb") as private_key:
        p_key = serialization.load_pem_private_key(
            private_key.read(),
            password=password.replace("////", "//").replace('"', "").encode()
            if password
            else None,
            backend=default_backend(),
        )

    pkb = p_key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )

    return pkb

def get_engine(env: str, resources_path: str, alias: str) -> (SfAlchemyEngine, list, str):
    """
    Get an SqlAlchemy engine based on environment. SSO connection mode is used
    :param env: environment, one of the following: dev, non_prod, cert and prod
    :param resources_path: resources folder path where to get an environment for provided alias
    :param alias: system alias or database identifier for configuration lookup
    :return: sqlalchemy.Engine
    """
    config = get_config(env, os.path.join(resources_path, alias))
    database_name = config.get("DB_CONNECTION", "database")
    schemas = config.get("GENERAL", "schemas").split(",")
    connect_mode = ConnectMode.SSO.value
    if os.environ.get("SNOWFLAKE_PRIVATE_KEY_FILE"):
        connect_mode = ConnectMode.KEY_PAIR.value
    registry.register("snowflake", "snowflake.sqlalchemy", "dialect")
    db_engine: SfAlchemyEngine = SfAlchemyEngine(config=get_config_dict(config, connect_mode=connect_mode))
    db_engine.database = database_name
    db_engine.env = env
    db_engine.user = config.get("DB_CONNECTION", "username")

    return db_engine, schemas, database_name


def get_user():
    """
    Get the username for authentication.
    Can be customized via SNOWFLAKE_USER environment variable,
    or will use system username with optional email domain.

    :return: Username for Snowflake authentication (e.g., user@domain.com)
    """
    # Check if user is explicitly set in environment
    if os.getenv("SNOWFLAKE_USER"):
        return os.getenv("SNOWFLAKE_USER")

    # Otherwise, use system username with optional email domain
    username = getpass.getuser()
    email_domain = os.getenv("SNOWFLAKE_EMAIL_DOMAIN", "")

    if email_domain:
        return f"{username}@{email_domain}"
    return username


def load_db(database_name: str, version: str, environment: str, metadata_db: str = "metadata.db") -> Database:
    engine: SqLiteAqlAlchemyEngine = get_metadata_engine(metadata_db=metadata_db)
    Session = sessionmaker(bind=engine)
    session = Session()

    query = session.query(Database).filter(
        and_(Database.database_name == database_name, Database.version == version, Database.environment == environment)
    )
    if not query.count():
        raise Exception(f"Database {database_name} v.{version} could not be found in {environment} environment")

    return query.one(), session


def load_comparator(
    source_env: str, target_env: str, database_name: str, metadata_db: str, src_version: str, trg_version: str
):
    validate(source_env, target_env, database_name, src_version, trg_version)

    one, session = load_db(
        database_name=database_name, metadata_db=metadata_db, version=src_version, environment=source_env
    )

    two, session = load_db(
        database_name=database_name, metadata_db=metadata_db, version=trg_version, environment=target_env
    )

    return one, two, session


def validate(source_env: str, target_env: str, alias: str, src_version: str, trg_version: str) -> bool:
    # Validate alias is provided
    if not alias or not alias.strip():
        raise Exception("Database alias must be provided. Use --alias parameter to specify your database identifier.")

    if source_env not in Environment.list():
        raise Exception(f"{Environment.list()} are the only environments supported.")

    if source_env == target_env and src_version == trg_version:
        raise Exception("Comparing a database to itself does not make any sense!")



