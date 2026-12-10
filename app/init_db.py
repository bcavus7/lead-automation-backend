from .database import engine
from .models import Inquiry


if __name__ == "__main__":
    Inquiry.metadata.create_all(engine)
