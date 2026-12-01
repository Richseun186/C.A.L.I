import uuid
from django.db import models
from django.contrib.auth.models import AbstractBaseUser, PermissionsMixin, BaseUserManager
from simple_history.models import HistoricalRecords

class CustomUserManager(BaseUserManager):
    def create_user(self, email=None, username=None, password=None, **extra_fields):
        if not email and not username:
            raise ValueError("Users must have an email address or username/admission number.")
        if email:
            email = self.normalize_email(email)
        user = self.model(email=email, username=username, **extra_fields)
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.save(using=self._db)
        return user

    def create_superuser(self, email=None, username=None, password=None, **extra_fields):
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        extra_fields.setdefault('role', UserRole.SUPER_ADMIN)
        if not username:
            username = email.split('@')[0] if email else 'admin'
        return self.create_user(email=email, username=username, password=password, **extra_fields)

class UserRole(models.TextChoices):
    SUPER_ADMIN = 'SUPER_ADMIN', 'Super Admin'
    PROPRIETOR = 'PROPRIETOR', 'Proprietor / Head of School'
    PRINCIPAL = 'PRINCIPAL', 'Principal (Secondary)'
    HEADMISTRESS = 'HEADMISTRESS', 'Headmistress (Primary/Early Years)'
    EXAM_OFFICER = 'EXAM_OFFICER', 'Exam Officer'
    CLASS_TEACHER = 'CLASS_TEACHER', 'Class Teacher'
    SUBJECT_TEACHER = 'SUBJECT_TEACHER', 'Subject Teacher'
    PARENT = 'PARENT', 'Parent'
    STUDENT = 'STUDENT', 'Student'

class TeacherSection(models.TextChoices):
    """The school section a teacher is onboarded into.

    Primary teachers teach every Primary subject; Secondary teachers may hold a
    form-teacher role, a subject-teacher role, or both (dual role).
    """
    PRIMARY = 'PRIMARY', 'Primary'
    SECONDARY = 'SECONDARY', 'Secondary'

class User(AbstractBaseUser, PermissionsMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(unique=True, null=True, blank=True)
    username = models.CharField(max_length=50, unique=True, null=True, blank=True, db_index=True)
    phone = models.CharField(max_length=20, null=True, blank=True, db_index=True)
    signature = models.ImageField(
        upload_to='signatures/', null=True, blank=True,
        help_text="Optional staff signature printed on report cards (class teachers, principal, etc.).",
    )
    first_name = models.CharField(max_length=60)
    last_name = models.CharField(max_length=60)
    role = models.CharField(max_length=20, choices=UserRole.choices, default=UserRole.STUDENT, db_index=True)
    teacher_section = models.CharField(
        max_length=20, choices=TeacherSection.choices, blank=True,
        help_text="Section a teaching-staff member belongs to (Primary or Secondary).",
    )
    subjects_taught = models.ManyToManyField(
        'academics.Subject', blank=True, related_name='teachers',
        help_text="Subjects this teacher is responsible for.",
    )
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    date_joined = models.DateTimeField(auto_now_add=True)

    objects = CustomUserManager()

    USERNAME_FIELD = 'username'
    REQUIRED_FIELDS = ['email']

    class Meta:
        indexes = [
            models.Index(fields=['email', 'role']),
            models.Index(fields=['username', 'role']),
        ]

    def __str__(self):
        return f"{self.get_full_name()} ({self.role})"

    def get_full_name(self):
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def is_form_teacher(self):
        """True when this user is the class/form teacher of at least one arm."""
        return self.managed_arms.exists()

    @property
    def is_subject_teacher(self):
        """True when this user has been assigned one or more subjects to teach."""
        return self.subjects_taught.exists()
