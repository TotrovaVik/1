# Импорты ORM-моделей для регистрации в Base.metadata
from app.projects.models import Project as Project
from app.reviews.models import ReviewCycle as ReviewCycle
from app.reviews.models import ReviewTask as ReviewTask
from app.reviews.models import TaskFile as TaskFile
from app.revisions.models import File as File
from app.revisions.models import Revision as Revision
from app.revisions.models import RevisionFile as RevisionFile
from app.revisions.models import RevisionNote as RevisionNote
from app.users.models import User as User
from app.users.models import UserSession as UserSession
