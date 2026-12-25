from contextlib import asynccontextmanager

from cryptography.fernet import Fernet
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Config
from app.models import Owner
from app.schemas import OwnerSettings


class Database:
    def __init__(self, config: Config):
        self.config = config
        self.engine = create_async_engine(config.db_url, pool_pre_ping=True, hide_parameters=True)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.cipher = Fernet(config.encryption_key.get_secret_value().encode())

    @asynccontextmanager
    async def transaction(self):
        async with self.sessions() as session, session.begin():
            yield session

    async def bootstrap(self):
        async with self.transaction() as s:
            if await s.get(Owner, self.config.owner_telegram_id):
                return  # Persisted settings remain authoritative after first setup.
            settings = OwnerSettings(
                provider=self.config.llm_provider,
                base_url=self.config.llm_base_url,
                model=self.config.llm_model,
            )
            # Competing API replicas may bootstrap the same new deployment.
            # Preserve persisted settings and secrets if another replica won.
            await s.execute(
                insert(Owner)
                .values(
                    id=self.config.owner_telegram_id,
                    settings=settings.model_dump(),
                    encrypted_llm_key=self.encrypt(self.config.llm_api_key.get_secret_value()),
                )
                .on_conflict_do_nothing(index_elements=[Owner.id])
            )

    def encrypt(self, value: str) -> str:
        return self.cipher.encrypt(value.encode()).decode() if value else ""

    def decrypt(self, value: str) -> str:
        return self.cipher.decrypt(value.encode()).decode() if value else ""
