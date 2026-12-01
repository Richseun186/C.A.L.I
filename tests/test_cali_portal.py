from decimal import Decimal
import tempfile
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.core import mail
from django.core.management import call_command
from django.contrib.auth import get_user_model
from apps.academics.models import (
    LevelGroup, LevelGroupCategory, AssessmentMode,
    AcademicSession, AcademicTerm, TermSession,
    SchoolClass, ClassArm, Subject, StudentProfile, ParentStudentLink,
    SchoolSettings, MasterSubjectBank,
)
from apps.assessments.models import ScoreSheet, StudentScore, ResultStatus
from apps.finance.models import StudentFeeStatus
from apps.results.calculation import get_grade_and_remark, generate_auto_remarks
from apps.results.models import TermResultSummary, PromotionStatus
from apps.results.promotion import apply_promotion, build_promotion_preview, next_school_class
from apps.accounts.auth_backends import SchoolAuthBackend
from django.core.files.uploadedfile import SimpleUploadedFile
from django.template.context import BaseContext

# Python 3.15 compatibility patch for test template context copier
def _safe_context_copy(self):
    duplicate = object.__new__(self.__class__)
    duplicate.__dict__.update(self.__dict__)
    duplicate.dicts = self.dicts[:]
    return duplicate
BaseContext.__copy__ = _safe_context_copy

User = get_user_model()

class CaliPortalTestCase(TestCase):
    def setUp(self):
        self.client = Client()

        # Session & Term
        self.session = AcademicSession.objects.create(
            name='2026/2027', start_date='2026-09-01', end_date='2027-07-20', is_active=True
        )
        self.term_session = TermSession.objects.create(
            session=self.session, term=AcademicTerm.FIRST, is_current=True
        )

        # Level Group
        self.lg_ss = LevelGroup.objects.create(
            category=LevelGroupCategory.SS,
            name='Senior Secondary',
            ca1_max=20, ca2_max=20, exam_max=60
        )

        # Class & Arm
        self.school_class = SchoolClass.objects.create(level_group=self.lg_ss, name='SS 1', code='SS1')
        self.arm = ClassArm.objects.create(school_class=self.school_class, arm_name='Gold')

        # Subject & Score Sheet
        self.subject = Subject.objects.create(level_group=self.lg_ss, name='Mathematics', code='MTH')
        self.sheet = ScoreSheet.objects.create(
            term_session=self.term_session, class_arm=self.arm, subject=self.subject, status=ResultStatus.DRAFT
        )

        # Assigned subject teacher for the sheet
        self.teacher_user = User.objects.create_user(
            username='teacher.gold', first_name='Ada', last_name='Okon', role='CLASS_TEACHER'
        )
        self.sheet.teacher = self.teacher_user
        self.sheet.save(update_fields=['teacher'])

        # Student
        self.student_user = User.objects.create_user(
            username='CALI/2026/999', first_name='Tunde', last_name='Bakare', role='STUDENT'
        )
        self.student_user.set_password('123456')
        self.student_user.save()

        self.student = StudentProfile.objects.create(
            user=self.student_user, admission_number='CALI/2026/999', current_arm=self.arm
        )

        # A parent linked to the pupil (must not reach the gradebook)
        self.parent_user = User.objects.create_user(
            username='08030000000', first_name='Bola', last_name='Bakare', role='PARENT'
        )
        ParentStudentLink.objects.create(student=self.student, parent=self.parent_user)

        self.score_entry = StudentScore.objects.create(
            score_sheet=self.sheet, student=self.student, ca1=Decimal('15.0'), ca2=Decimal('15.0'), exam=Decimal('45.0')
        )

    def test_grade_calculation_engine(self):
        """Tests that WAEC 9-point scale correctly computes A1 to F9"""
        grade, remark = get_grade_and_remark(Decimal('78.0'), LevelGroupCategory.SS)
        self.assertEqual(grade, 'A1')
        self.assertEqual(remark, 'Excellent')

        grade_c, _ = get_grade_and_remark(Decimal('58.0'), LevelGroupCategory.SS)
        self.assertEqual(grade_c, 'C5')

        # Primary test
        pri_grade, pri_rem = get_grade_and_remark(Decimal('85.0'), LevelGroupCategory.PRIMARY)
        self.assertEqual(pri_grade, 'A')

    def test_auth_with_admission_number_and_pin(self):
        """Tests that students/parents authenticate seamlessly with Admission Number + PIN"""
        user = SchoolAuthBackend().authenticate(request=None, username='CALI/2026/999', password='123456')
        self.assertIsNotNone(user)
        self.assertEqual(user.username, 'CALI/2026/999')

    def test_htmx_score_update(self):
        """Tests debounced HTMX cell update recalculates total and grade"""
        self.client.force_login(self.teacher_user)
        response = self.client.post(
            reverse('assessments:update-score-cell', kwargs={'score_id': self.score_entry.id}),
            {'field': 'exam', 'value': '55.0'}
        )
        self.assertEqual(response.status_code, 200)
        self.score_entry.refresh_from_db()
        self.assertEqual(self.score_entry.exam, Decimal('55.0'))
        self.assertEqual(self.score_entry.total, Decimal('85.0'))
        self.assertEqual(self.score_entry.grade, 'A1')

    def test_gradebook_denies_parents_and_pupils(self):
        """Parents and pupils must not read or edit a gradebook."""
        for user in (self.student_user, self.parent_user):
            self.client.force_login(user)

            detail = self.client.get(
                reverse('assessments:sheet-detail', kwargs={'sheet_id': self.sheet.id})
            )
            self.assertEqual(detail.status_code, 403)

            edit = self.client.post(
                reverse('assessments:update-score-cell', kwargs={'score_id': self.score_entry.id}),
                {'field': 'exam', 'value': '59.0'}
            )
            self.assertEqual(edit.status_code, 403)

        # The denied requests wrote nothing.
        self.score_entry.refresh_from_db()
        self.assertEqual(self.score_entry.exam, Decimal('45.0'))

    def test_unrelated_teacher_cannot_touch_another_gradebook(self):
        """A teacher not assigned to the sheet cannot open or edit it."""
        outsider = User.objects.create_user(username='outsider', role='SUBJECT_TEACHER')
        self.client.force_login(outsider)

        detail = self.client.get(
            reverse('assessments:sheet-detail', kwargs={'sheet_id': self.sheet.id})
        )
        self.assertEqual(detail.status_code, 403)

        edit = self.client.post(
            reverse('assessments:update-score-cell', kwargs={'score_id': self.score_entry.id}),
            {'field': 'exam', 'value': '59.0'}
        )
        self.assertEqual(edit.status_code, 403)

    def test_assigned_teacher_and_admin_can_open_gradebook(self):
        """The assigned teacher and administrators retain gradebook access."""
        admin = User.objects.create_user(username='principal', role='PRINCIPAL')
        for user in (self.teacher_user, admin):
            self.client.force_login(user)
            detail = self.client.get(
                reverse('assessments:sheet-detail', kwargs={'sheet_id': self.sheet.id})
            )
            self.assertEqual(detail.status_code, 200)

    def test_sheet_transition_requires_post(self):
        """Sheet state changes must not be triggerable by a cross-site GET."""
        self.client.force_login(self.teacher_user)
        url = reverse(
            'assessments:transition-sheet',
            kwargs={'sheet_id': self.sheet.id, 'new_status': 'SUBMITTED'},
        )

        self.assertEqual(self.client.get(url).status_code, 405)
        self.sheet.refresh_from_db()
        self.assertEqual(self.sheet.status, ResultStatus.DRAFT)

        self.assertEqual(self.client.post(url).status_code, 302)
        self.sheet.refresh_from_db()
        self.assertEqual(self.sheet.status, ResultStatus.SUBMITTED)

    def test_unassigned_subject_teacher_cannot_submit_sheet(self):
        """A subject teacher may submit only their assigned score sheet."""
        outsider = User.objects.create_user(username='outsider.submit', role='SUBJECT_TEACHER')
        self.client.force_login(outsider)
        url = reverse(
            'assessments:transition-sheet',
            kwargs={'sheet_id': self.sheet.id, 'new_status': ResultStatus.SUBMITTED},
        )

        self.assertEqual(self.client.post(url).status_code, 403)
        self.sheet.refresh_from_db()
        self.assertEqual(self.sheet.status, ResultStatus.DRAFT)

    def test_bulk_activate_core_requires_post_and_allows_role_admins(self):
        """Bulk activation rejects GET and accepts a role-based admin."""
        principal = User.objects.create_user(username='head.teacher', role='PRINCIPAL')
        self.client.force_login(principal)
        url = reverse('academics:bulk-core', kwargs={'level_cat': 'SS'})

        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url).status_code, 302)

    def test_toggle_subject_offering_requires_post(self):
        """Subject toggle rejects a cross-site GET."""
        exam_officer = User.objects.create_user(username='exam.officer', role='EXAM_OFFICER')
        self.client.force_login(exam_officer)
        url = reverse('academics:toggle-subject', kwargs={'master_id': self.subject.id})

        self.assertEqual(self.client.get(url).status_code, 405)

    def test_report_card_viewable_when_fees_unpaid(self):
        """With no paywall, an unpaid pupil can still open their own report card."""
        self._fee_status()
        self.client.force_login(self.student_user)
        url = reverse('results:view-report', kwargs={
            'term_session_id': self.term_session.id,
            'student_id': self.student.id
        })
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Terminal Result Locked")

    def test_admin_can_toggle_fee_clearance(self):
        """An administrator flips a pupil's paid/unpaid flag from the directory."""
        self._fee_status()
        admin = User.objects.create_user(username='bursar', role='PRINCIPAL')
        self.client.force_login(admin)
        url = reverse('finance:toggle-clearance', kwargs={'student_id': self.student.id})

        self.assertEqual(self.client.post(url).status_code, 302)
        fee = StudentFeeStatus.objects.get(student=self.student, term_session=self.term_session)
        self.assertTrue(fee.has_cleared_fees)

        self.assertEqual(self.client.post(url).status_code, 302)
        fee.refresh_from_db()
        self.assertFalse(fee.has_cleared_fees)

    def test_fee_toggle_requires_post_and_admin(self):
        """The fee flag can't be flipped by a GET or by non-administrators."""
        url = reverse('finance:toggle-clearance', kwargs={'student_id': self.student.id})

        teacher = User.objects.create_user(username='class.teacher', role='CLASS_TEACHER')
        self.client.force_login(teacher)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url).status_code, 403)
        # A teacher never sees the toggle in the directory.
        directory = self.client.get(reverse('portal:students'))
        self.assertNotContains(directory, url)

        admin = User.objects.create_user(username='head.teacher', role='PRINCIPAL')
        self.client.force_login(admin)
        self.assertEqual(self.client.get(url).status_code, 405)

    def _fee_status(self, total_paid='0.00'):
        return StudentFeeStatus.objects.create(
            student=self.student, term_session=self.term_session,
            total_billed=Decimal('100000.00'), total_paid=Decimal(total_paid),
            balance=Decimal('100000.00') - Decimal(total_paid),
        )

    @override_settings(DEBUG=False)
    def test_demo_seed_command_refuses_to_run_in_production(self):
        """Demo accounts with known passwords must never be seeded with DEBUG off."""
        from django.core.management import call_command
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            call_command('seed_cali_school')

    def test_student_and_class_directories_accessible_by_admin(self):
        """Tests that administrators can access both Student and Class directories"""
        admin_user = User.objects.create_user(
            username='admin@calischools.ng', email='admin@calischools.ng', role='SUPER_ADMIN', is_staff=True
        )
        admin_user.set_password('AdminPass123!')
        admin_user.save()

        self.client.force_login(admin_user)

        # 1. Test student directory
        res_students = self.client.get(reverse('portal:students'))
        self.assertEqual(res_students.status_code, 200)
        self.assertContains(res_students, "Enrolled Students &amp; Pupils")
        self.assertContains(res_students, "CALI/2026/999")
        self.assertContains(res_students, "Tunde Bakare")
        # Administrators get the inline paid/unpaid toggle.
        self.assertContains(
            res_students,
            reverse('finance:toggle-clearance', args=[self.student.id]),
        )

        # 2. Test class directory
        res_classes = self.client.get(reverse('portal:classes'))
        self.assertEqual(res_classes.status_code, 200)
        self.assertContains(res_classes, "Academic Classes &amp; Arms")
        self.assertContains(res_classes, "SS 1")

        # 3. Test admin dashboard has student roster and clickable stat links
        res_dash = self.client.get(reverse('portal:dashboard'))
        self.assertEqual(res_dash.status_code, 200)
        self.assertContains(res_dash, reverse('portal:students'))
        self.assertContains(res_dash, reverse('portal:classes'))

    def test_admin_login_and_student_enrollment_pages_render(self):
        """Tests that the admin login and student enrollment forms render."""
        login_response = self.client.get('/admin/login/', secure=True)
        self.assertEqual(login_response.status_code, 200)

        admin_user = User.objects.create_superuser(
            username='enrollment-admin',
            email='enrollment-admin@calischools.ng',
            password='AdminPass123!',
        )
        self.client.force_login(admin_user)

        enrollment_response = self.client.get('/admin/academics/studentprofile/add/', secure=True)
        self.assertEqual(enrollment_response.status_code, 200)

    def test_admin_can_open_any_report_card(self):
        """A school administrator can open a report card regardless of fee status."""
        admin_user = User.objects.create_user(
            username='principal@calischools.ng', email='principal@calischools.ng', role='PRINCIPAL', is_staff=True
        )
        admin_user.set_password('AdminPass123!')
        admin_user.save()

        # Fee unpaid
        StudentFeeStatus.objects.get_or_create(
            student=self.student, term_session=self.term_session,
            defaults={
                'total_billed': Decimal('100000.00'),
                'total_paid': Decimal('0.00'),
                'balance': Decimal('100000.00'),
                'has_cleared_fees': False
            }
        )

        self.client.force_login(admin_user)
        url = reverse('results:view-report', kwargs={
            'term_session_id': self.term_session.id,
            'student_id': self.student.id
        })
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        # Should not be locked with paywall
        self.assertNotContains(response, "Terminal Result Locked")
        self.assertContains(response, "CALI/2026/999")

    def test_admin_adds_teacher_with_auto_generated_id_and_password(self):
        """Admin adds a teacher; the system generates a unique staff ID and password."""
        admin_user = User.objects.create_user(
            username='super@calischools.ng', email='super@calischools.ng', role='SUPER_ADMIN', is_staff=True
        )
        admin_user.set_password('AdminPass123!')
        admin_user.save()
        self.client.force_login(admin_user)

        response = self.client.post(reverse('portal:teachers'), {
            'first_name': 'Ngozi',
            'last_name': 'Balogun',
            'role': 'CLASS_TEACHER',
            'email': 'ngozi.balogun@calischools.ng',
            'class_arm': self.arm.id,
        })
        self.assertEqual(response.status_code, 200)

        creds = response.context['new_credentials']
        self.assertIsNotNone(creds)
        self.assertRegex(creds['identifier'], r'^CALI/TCH/\d{4}/\d{3,}$')
        self.assertTrue(creds['password'])
        self.assertEqual(creds['assigned_arm'], str(self.arm))

        teacher = User.objects.get(username=creds['identifier'])
        self.assertEqual(teacher.role, 'CLASS_TEACHER')
        self.assertEqual(teacher.get_full_name(), 'Ngozi Balogun')

        # The teacher was attached as the chosen class arm's class teacher.
        self.arm.refresh_from_db()
        self.assertEqual(self.arm.class_teacher_id, teacher.pk)

        # The auto-generated credentials must actually work for login.
        authed = SchoolAuthBackend().authenticate(
            request=None, username=creds['identifier'], password=creds['password']
        )
        self.assertIsNotNone(authed)
        self.assertEqual(authed.pk, teacher.pk)

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_teacher_signature_uploaded_at_onboarding(self):
        """An optional signature uploaded while onboarding a teacher is stored on the user."""
        self.client.force_login(self._make_admin(username='onboard-admin@calischools.ng'))

        sig = SimpleUploadedFile('class_teacher_sig.png', b'\x89PNG\r\n\x1a\n', content_type='image/png')
        response = self.client.post(reverse('portal:teachers'), {
            'first_name': 'Yemi',
            'last_name': 'Ade',
            'role': 'CLASS_TEACHER',
            'class_arm': self.arm.id,
            'signature': sig,
        })
        self.assertEqual(response.status_code, 200)

        teacher = User.objects.get(username=response.context['new_credentials']['identifier'])
        self.assertTrue(teacher.signature)
        self.assertIn('class_teacher_sig', teacher.signature.name)

    def test_teacher_signature_is_optional(self):
        """A teacher can be onboarded without a signature; it may be added later."""
        self.client.force_login(self._make_admin(username='onboard-admin2@calischools.ng'))

        response = self.client.post(reverse('portal:teachers'), {
            'first_name': 'Bola',
            'last_name': 'Okafor',
            'role': 'CLASS_TEACHER',
            'class_arm': self.arm.id,
        })
        self.assertEqual(response.status_code, 200)

        teacher = User.objects.get(username=response.context['new_credentials']['identifier'])
        self.assertFalse(teacher.signature)

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_admin_can_add_or_remove_teacher_signature_later(self):
        """Admin can add a signature after onboarding, then remove it again."""
        self.client.force_login(self._make_admin(username='onboard-admin3@calischools.ng'))

        teacher = User.objects.create_user(
            username='CALI/TCH/2026/850', first_name='Chidi', last_name='Nwosu', role='CLASS_TEACHER'
        )
        url = reverse('portal:teacher-signature', kwargs={'teacher_id': teacher.id})

        # Add later.
        response = self.client.post(url, {
            'signature': SimpleUploadedFile('late_sig.png', b'\x89PNG\r\n\x1a\n', content_type='image/png')
        })
        self.assertEqual(response.status_code, 302)
        teacher.refresh_from_db()
        self.assertTrue(teacher.signature)

        # Remove later.
        self.client.post(url, {'clear_signature': '1'})
        teacher.refresh_from_db()
        self.assertFalse(teacher.signature)

    def test_non_admin_cannot_update_teacher_signature(self):
        """A plain student cannot hit the signature update endpoint."""
        teacher = User.objects.create_user(
            username='CALI/TCH/2026/860', first_name='Efe', last_name='Idowu', role='CLASS_TEACHER'
        )
        self.client.force_login(self.student_user)
        url = reverse('portal:teacher-signature', kwargs={'teacher_id': teacher.id})
        self.assertEqual(self.client.post(url, {'clear_signature': '1'}).status_code, 302)
        teacher.refresh_from_db()
        self.assertFalse(teacher.signature)

    def test_admin_can_edit_teacher_record(self):
        """An administrator can update a teacher's details, role and section."""
        self.client.force_login(self._make_admin(username='teacher-edit-admin@calischools.ng'))
        teacher = User.objects.create_user(
            username='CALI/TCH/2026/870', first_name='Ngozi', last_name='Eze',
            role='CLASS_TEACHER', teacher_section='PRIMARY',
        )
        url = reverse('portal:teacher-edit', kwargs={'teacher_id': teacher.id})
        response = self.client.post(url, {
            'first_name': 'Ngozika',
            'last_name': 'Eze-Okafor',
            'email': 'ngozi@calischools.ng',
            'phone': '08031234567',
            'role': 'SUBJECT_TEACHER',
            'section': 'SECONDARY',
            'is_active': 'on',
        })
        self.assertEqual(response.status_code, 302)
        teacher.refresh_from_db()
        self.assertEqual(teacher.first_name, 'Ngozika')
        self.assertEqual(teacher.last_name, 'Eze-Okafor')
        self.assertEqual(teacher.email, 'ngozi@calischools.ng')
        self.assertEqual(teacher.phone, '08031234567')
        self.assertEqual(teacher.role, 'SUBJECT_TEACHER')
        self.assertEqual(teacher.teacher_section, 'SECONDARY')

    def test_admin_can_deactivate_and_reactivate_teacher(self):
        """Clearing the active flag deactivates a teacher; restoring it reactivates."""
        self.client.force_login(self._make_admin(username='teacher-active-admin@calischools.ng'))
        teacher = User.objects.create_user(
            username='CALI/TCH/2026/871', first_name='Uche', last_name='Bello', role='CLASS_TEACHER',
        )
        url = reverse('portal:teacher-edit', kwargs={'teacher_id': teacher.id})

        self.client.post(url, {
            'first_name': 'Uche', 'last_name': 'Bello', 'role': 'CLASS_TEACHER',
        })
        teacher.refresh_from_db()
        self.assertFalse(teacher.is_active)

        self.client.post(url, {
            'first_name': 'Uche', 'last_name': 'Bello', 'role': 'CLASS_TEACHER', 'is_active': 'on',
        })
        teacher.refresh_from_db()
        self.assertTrue(teacher.is_active)

    def test_admin_can_delete_teacher_and_release_form_arm(self):
        """Deleting a teacher removes the account and frees the class arm they held."""
        self.client.force_login(self._make_admin(username='teacher-del-admin@calischools.ng'))
        teacher = User.objects.create_user(
            username='CALI/TCH/2026/872', first_name='Femi', last_name='Adeyemi', role='CLASS_TEACHER',
        )
        self.arm.class_teacher = teacher
        self.arm.save(update_fields=['class_teacher'])

        url = reverse('portal:teacher-delete', kwargs={'teacher_id': teacher.id})
        self.assertEqual(self.client.post(url).status_code, 302)

        self.assertFalse(User.objects.filter(id=teacher.id).exists())
        self.arm.refresh_from_db()
        self.assertIsNone(self.arm.class_teacher)

    def test_admin_cannot_delete_own_account(self):
        """An administrator cannot remove their own staff account."""
        admin = self._make_admin(username='self-delete-admin@calischools.ng')
        self.client.force_login(admin)
        url = reverse('portal:teacher-delete', kwargs={'teacher_id': admin.id})
        self.client.post(url)
        self.assertTrue(User.objects.filter(id=admin.id).exists())

    def test_non_admin_cannot_edit_or_delete_teacher(self):
        """A plain student cannot edit or delete a staff record."""
        teacher = User.objects.create_user(
            username='CALI/TCH/2026/873', first_name='Grace', last_name='Umeh', role='CLASS_TEACHER',
        )
        self.client.force_login(self.student_user)

        self.client.post(reverse('portal:teacher-edit', kwargs={'teacher_id': teacher.id}), {
            'first_name': 'Hacked', 'last_name': 'Name', 'role': 'SUBJECT_TEACHER',
        })
        self.client.post(reverse('portal:teacher-delete', kwargs={'teacher_id': teacher.id}))

        teacher.refresh_from_db()
        self.assertEqual(teacher.first_name, 'Grace')
        self.assertTrue(User.objects.filter(id=teacher.id).exists())

    def test_admin_enrolls_student_with_auto_generated_admission_number_and_pin(self):
        """Admin enrolls a student; the system generates an admission number and PIN."""
        admin_user = User.objects.create_user(
            username='super2@calischools.ng', email='super2@calischools.ng', role='SUPER_ADMIN', is_staff=True
        )
        admin_user.set_password('AdminPass123!')
        admin_user.save()
        self.client.force_login(admin_user)

        response = self.client.post(reverse('portal:enroll-student'), {
            'first_name': 'Aisha',
            'last_name': 'Yusuf',
            'current_arm': self.arm.id,
            'gender': 'F',
            'department': 'NONE',
        })
        self.assertEqual(response.status_code, 200)

        creds = response.context['new_credentials']
        self.assertIsNotNone(creds)
        self.assertRegex(creds['identifier'], r'^CALI/\d{4}/\d{3,}$')
        self.assertRegex(creds['password'], r'^\d{6}$')

        student = StudentProfile.objects.get(admission_number=creds['identifier'])
        self.assertEqual(student.user.username, creds['identifier'])
        self.assertEqual(student.user.get_full_name(), 'Aisha Yusuf')
        self.assertEqual(student.current_arm_id, self.arm.id)

        # Student can authenticate with the generated admission number + PIN.
        authed = SchoolAuthBackend().authenticate(
            request=None, username=creds['identifier'], password=creds['password']
        )
        self.assertIsNotNone(authed)
        self.assertEqual(authed.pk, student.user.pk)

    def test_non_admin_cannot_access_onboarding_tools(self):
        """A plain student account cannot reach the teacher or enrollment tools."""
        self.client.force_login(self.student_user)
        self.assertEqual(self.client.get(reverse('portal:teachers')).status_code, 302)
        self.assertEqual(self.client.get(reverse('portal:enroll-student')).status_code, 302)

    def _make_subject_admin(self):
        admin_user = User.objects.create_user(
            username='subjects-admin@calischools.ng', email='subjects-admin@calischools.ng',
            role='SUPER_ADMIN', is_staff=True,
        )
        admin_user.set_password('AdminPass123!')
        admin_user.save()
        return admin_user

    def test_admin_can_add_and_remove_subjects(self):
        """Admin creates a custom subject and later removes it from the curriculum."""
        self.client.force_login(self._make_subject_admin())

        response = self.client.post(reverse('academics:create-subject'), {
            'level': LevelGroupCategory.SS,
            'name': 'Further Mathematics',
            'department': 'SCIENCE',
        })
        self.assertEqual(response.status_code, 302)

        subject = Subject.objects.get(level_group=self.lg_ss, name='Further Mathematics')
        self.assertIsNone(subject.master_subject)
        self.assertTrue(subject.is_active)
        self.assertTrue(subject.code)

        # Duplicate names within the same level group are rejected.
        self.client.post(reverse('academics:create-subject'), {
            'level': LevelGroupCategory.SS,
            'name': 'further mathematics',
        })
        self.assertEqual(
            Subject.objects.filter(level_group=self.lg_ss, name__iexact='Further Mathematics').count(), 1
        )

        # Remove the subject.
        response = self.client.post(reverse('academics:delete-subject', kwargs={'subject_id': subject.id}))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Subject.objects.filter(id=subject.id).exists())

    def test_subject_with_recorded_scores_is_unoffered_not_deleted(self):
        """Deleting a subject that has score sheets preserves the data by unoffering it."""
        self.client.force_login(self._make_subject_admin())

        subject = Subject.objects.create(
            level_group=self.lg_ss, name='Chemistry', code='CHEM', department='SCIENCE', is_active=True
        )
        ScoreSheet.objects.create(
            term_session=self.term_session, class_arm=self.arm, subject=subject, status=ResultStatus.DRAFT
        )

        response = self.client.post(reverse('academics:delete-subject', kwargs={'subject_id': subject.id}))
        self.assertEqual(response.status_code, 302)

        subject.refresh_from_db()
        self.assertFalse(subject.is_active)
        self.assertTrue(Subject.objects.filter(id=subject.id).exists())

    def test_non_admin_cannot_manage_subjects(self):
        """A student account cannot create, edit or delete subjects."""
        self.client.force_login(self.student_user)

        create = self.client.post(
            reverse('academics:create-subject'), {'level': LevelGroupCategory.SS, 'name': 'Astronomy'}
        )
        self.assertEqual(create.status_code, 403)

        subject = Subject.objects.create(level_group=self.lg_ss, name='Biology', code='BIO')
        delete = self.client.post(reverse('academics:delete-subject', kwargs={'subject_id': subject.id}))
        self.assertEqual(delete.status_code, 403)
        self.assertTrue(Subject.objects.filter(id=subject.id).exists())

        edit = self.client.post(
            reverse('academics:edit-subject', kwargs={'subject_id': subject.id}),
            {'name': 'Renamed', 'is_active': 'on'},
        )
        self.assertEqual(edit.status_code, 403)
        subject.refresh_from_db()
        self.assertEqual(subject.name, 'Biology')

    def test_admin_can_edit_school_subject(self):
        """Admin edits a subject's name, code, department and offered status."""
        self.client.force_login(self._make_subject_admin())

        subject = Subject.objects.create(
            level_group=self.lg_ss, name='Futher Maths', code='F-MTH',
            department='SCIENCE', is_active=True,
        )
        response = self.client.post(
            reverse('academics:edit-subject', kwargs={'subject_id': subject.id}),
            {'name': 'Further Mathematics', 'code': 'FMTH', 'department': 'SCIENCE', 'is_elective': 'on'},
        )
        self.assertEqual(response.status_code, 302)

        subject.refresh_from_db()
        self.assertEqual(subject.name, 'Further Mathematics')
        self.assertEqual(subject.code, 'FMTH')
        self.assertEqual(subject.department, 'SCIENCE')
        self.assertTrue(subject.is_elective)
        # is_active omitted -> the subject is unoffered.
        self.assertFalse(subject.is_active)

    def test_edit_subject_rejects_duplicate_name(self):
        """Editing to a name that already exists in the level group is rejected."""
        self.client.force_login(self._make_subject_admin())

        Subject.objects.create(level_group=self.lg_ss, name='Biology', code='BIO')
        physics = Subject.objects.create(level_group=self.lg_ss, name='Physics', code='PHY')

        self.client.post(
            reverse('academics:edit-subject', kwargs={'subject_id': physics.id}),
            {'name': 'biology', 'code': 'PHY', 'is_active': 'on'},
        )

        physics.refresh_from_db()
        self.assertEqual(physics.name, 'Physics')

    def _make_admin(self, username='settings-admin@calischools.ng', role='SUPER_ADMIN'):
        admin_user = User.objects.create_user(
            username=username, email=username, role=role, is_staff=True
        )
        admin_user.set_password('AdminPass123!')
        admin_user.save()
        return admin_user

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_admin_can_manage_school_settings_with_branding_uploads(self):
        """Admin saves the motto, address and uploads logo & report-card signatures."""
        self.client.force_login(self._make_admin())

        logo = SimpleUploadedFile('logo.png', b'\x89PNG\r\n\x1a\n', content_type='image/png')
        principal_sig = SimpleUploadedFile('principal.png', b'\x89PNG\r\n\x1a\n', content_type='image/png')
        teacher_sig = SimpleUploadedFile('teacher.png', b'\x89PNG\r\n\x1a\n', content_type='image/png')

        response = self.client.post(reverse('portal:settings'), {
            'name': 'CALI International Schools',
            'motto': 'Knowledge, Integrity, Service',
            'address': '12 Adeola Odeku Street, Victoria Island, Lagos',
            'logo': logo,
            'principal_signature': principal_sig,
            'class_teacher_signature': teacher_sig,
        })
        self.assertEqual(response.status_code, 302)

        school = SchoolSettings.get_solo()
        self.assertEqual(school.name, 'CALI International Schools')
        self.assertEqual(school.motto, 'Knowledge, Integrity, Service')
        self.assertEqual(school.address, '12 Adeola Odeku Street, Victoria Island, Lagos')
        self.assertTrue(school.logo)
        self.assertTrue(school.principal_signature)
        self.assertTrue(school.class_teacher_signature)
        # Settings are a single row across the system.
        self.assertEqual(SchoolSettings.objects.count(), 1)

    def test_dark_mode_toggle_is_available(self):
        """Every page ships the dark-mode toggle, config and no-flash bootstrap."""
        response = self.client.get(reverse('portal:landing'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'cali-theme-toggle')
        self.assertContains(response, "darkMode: 'class'")
        self.assertContains(response, 'cali-theme')

    def test_admin_dashboard_limits_roster_and_uses_current_term_sheets(self):
        """Admin dashboard renders a small roster preview and the active-term queue."""
        historical_term = TermSession.objects.create(
            session=self.session, term=AcademicTerm.SECOND, is_current=False
        )
        ScoreSheet.objects.create(
            term_session=historical_term,
            class_arm=self.arm,
            subject=self.subject,
        )
        for index in range(9):
            student_user = User.objects.create_user(
                username=f'CALI/2026/{index + 100:03}',
                first_name=f'Student{index}',
                last_name='Test',
                role='STUDENT',
            )
            StudentProfile.objects.create(
                user=student_user,
                admission_number=f'CALI/2026/{index + 100:03}',
                current_arm=self.arm,
            )

        self.client.force_login(self._make_admin())
        response = self.client.get(reverse('portal:dashboard'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['recent_students']), 8)
        self.assertEqual(len(response.context['all_sheets']), 1)

    def test_teacher_dashboard_uses_annotated_score_count(self):
        """Teacher gradebook cards receive score totals from their eager-loaded query."""
        teacher = User.objects.create_user(
            username='dashboard_teacher',
            first_name='Grade',
            last_name='Teacher',
            role='CLASS_TEACHER',
        )
        self.sheet.teacher = teacher
        self.sheet.save(update_fields=['teacher'])

        self.client.force_login(teacher)
        response = self.client.get(reverse('portal:dashboard'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['teacher_sheets'][0].score_count, 1)
        self.assertContains(response, 'Pupils enrolled: 1')

    def test_logout_redirects_to_portal_landing(self):
        """Logging out returns users to the CALI portal, not Django's default page."""
        self.client.force_login(self.student_user)

        response = self.client.post(reverse('accounts:logout'))

        self.assertRedirects(response, reverse('portal:landing'))
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_admin_logout_redirects_to_portal_landing(self):
        """Django admin logout returns to the CALI portal instead of its default page."""
        self.client.force_login(self._make_admin())

        response = self.client.post(reverse('admin:logout'))

        self.assertRedirects(response, reverse('portal:landing'))
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_non_admin_cannot_manage_school_settings(self):
        """A plain student account cannot reach or update the school settings page."""
        self.client.force_login(self.student_user)
        self.assertEqual(self.client.get(reverse('portal:settings')).status_code, 302)
        self.assertEqual(
            self.client.post(reverse('portal:settings'), {'motto': 'Hacked'}).status_code, 302
        )
        self.assertFalse(SchoolSettings.objects.exists())

    def test_auto_remarks_generated_from_performance(self):
        """Automated comments vary by performance band and level category."""
        top_teacher, top_head = generate_auto_remarks(80, LevelGroupCategory.SS)
        weak_teacher, weak_head = generate_auto_remarks(20, LevelGroupCategory.SS)

        self.assertNotEqual(top_teacher, weak_teacher)
        self.assertIn('outstanding', top_teacher.lower())
        self.assertIn('below expectation', weak_head.lower())

        ey_teacher, _ = generate_auto_remarks(90, LevelGroupCategory.EARLY_YEARS)
        self.assertIn('excellent', ey_teacher.lower())

    def test_report_card_renders_school_branding_and_auto_remarks(self):
        """Report card shows school name/motto/address and an auto remark when none was recorded."""
        self.client.force_login(self._make_admin(role='PRINCIPAL'))

        SchoolSettings.objects.create(
            pk=1, name='CALI Model College',
            motto='Excel Beyond Limits', address='1 Learning Way, Yaba, Lagos'
        )
        # A strong average with no manually recorded remarks.
        TermResultSummary.objects.create(
            student=self.student, term_session=self.term_session, average=Decimal('82.00')
        )

        url = reverse('results:view-report', kwargs={
            'term_session_id': self.term_session.id,
            'student_id': self.student.id,
        })
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'CALI Model College')
        self.assertContains(response, 'Excel Beyond Limits')
        self.assertContains(response, '1 Learning Way, Yaba, Lagos')
        # SS level falls back to the automated (performance-based) teacher remark.
        self.assertContains(response, 'outstanding')

    def _report_url(self, student):
        return reverse('results:view-report', kwargs={
            'term_session_id': self.term_session.id,
            'student_id': student.id,
        })

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_report_card_prefers_class_teacher_signature(self):
        """The arm's class teacher's own signature is printed, over the school-wide one."""
        self.client.force_login(self._make_admin(username='sig-admin@calischools.ng', role='PRINCIPAL'))

        school_sig = SimpleUploadedFile('school_wide_sig.png', b'\x89PNG\r\n\x1a\n', content_type='image/png')
        school = SchoolSettings.get_solo()
        school.class_teacher_signature = school_sig
        school.save()

        teacher = User.objects.create_user(
            username='CALI/TCH/2026/700', first_name='Ada', last_name='Eze', role='CLASS_TEACHER',
            signature=SimpleUploadedFile('teacher_personal_sig.png', b'\x89PNG\r\n\x1a\n', content_type='image/png'),
        )
        self.arm.class_teacher = teacher
        self.arm.save(update_fields=['class_teacher'])

        TermResultSummary.objects.create(
            student=self.student, term_session=self.term_session, average=Decimal('75.00')
        )

        response = self.client.get(self._report_url(self.student))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'teacher_personal_sig')
        self.assertNotContains(response, 'school_wide_sig')

    def test_senior_secondary_report_is_grade_based(self):
        """SS reports grades only — no class rank or subject positions."""
        self.client.force_login(self._make_admin(role='PRINCIPAL'))
        TermResultSummary.objects.create(
            student=self.student, term_session=self.term_session,
            average=Decimal('82.00'), class_position=3, out_of=30,
        )

        response = self.client.get(self._report_url(self.student))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Class Rank')
        self.assertNotContains(response, 'Rank:')
        self.assertContains(response, 'Grade')

    def test_junior_secondary_report_is_position_based(self):
        """JSS reports class standing — class rank and subject positions are shown."""
        lg_jss = LevelGroup.objects.create(
            category=LevelGroupCategory.JSS, name='Junior Secondary',
            ca1_max=20, ca2_max=20, exam_max=60, enable_positions=True,
        )
        jss_class = SchoolClass.objects.create(level_group=lg_jss, name='JSS 2', code='JS2', order=2)
        jss_arm = ClassArm.objects.create(school_class=jss_class, arm_name='Blue')

        self.student.current_arm = jss_arm
        self.student.save()

        self.client.force_login(self._make_admin(username='jss-admin@calischools.ng', role='PRINCIPAL'))
        TermResultSummary.objects.create(
            student=self.student, term_session=self.term_session,
            average=Decimal('82.00'), class_position=3, out_of=30,
        )

        response = self.client.get(self._report_url(self.student))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Class Rank')
        self.assertContains(response, 'Rank:')

    def test_position_based_categories(self):
        """Primary and JSS rank by position; Early Years and SS report grades only."""
        from apps.results.calculation import is_position_based

        self.assertTrue(is_position_based(LevelGroupCategory.PRIMARY))
        self.assertTrue(is_position_based(LevelGroupCategory.JSS))
        self.assertFalse(is_position_based(LevelGroupCategory.EARLY_YEARS))
        self.assertFalse(is_position_based(LevelGroupCategory.SS))

    def test_primary_and_early_years_report_cards_render(self):
        """The primary (position based) and early-years (grade based) cards render cleanly."""
        self.client.force_login(self._make_admin(username='sections-admin@calischools.ng', role='HEADMISTRESS'))

        # Primary — position based.
        lg_pri = LevelGroup.objects.create(
            category=LevelGroupCategory.PRIMARY, name='Primary',
            ca1_max=10, ca2_max=10, exam_max=80, enable_positions=True,
        )
        pri_class = SchoolClass.objects.create(level_group=lg_pri, name='Primary 4', code='PR4', order=4)
        pri_arm = ClassArm.objects.create(school_class=pri_class, arm_name='Diamond')
        self.student.current_arm = pri_arm
        self.student.save()
        TermResultSummary.objects.create(
            student=self.student, term_session=self.term_session,
            average=Decimal('70.00'), class_position=2, out_of=25,
        )
        r_pri = self.client.get(self._report_url(self.student))
        self.assertEqual(r_pri.status_code, 200)
        self.assertContains(r_pri, 'PRIMARY SECTION')

        # Early Years — grade based (developmental ratings, no positions).
        lg_ey = LevelGroup.objects.create(
            category=LevelGroupCategory.EARLY_YEARS, name='Early Years',
            ca1_max=20, ca2_max=20, exam_max=60, enable_positions=False,
        )
        ey_class = SchoolClass.objects.create(level_group=lg_ey, name='Nursery 2', code='NUR2', order=2)
        ey_arm = ClassArm.objects.create(school_class=ey_class, arm_name='Rainbow')
        self.student.current_arm = ey_arm
        self.student.save()
        r_ey = self.client.get(self._report_url(self.student))
        self.assertEqual(r_ey.status_code, 200)
        self.assertContains(r_ey, 'EARLY YEARS')

    # ------------------------------------------------------------------
    # End-of-session promotion
    # ------------------------------------------------------------------
    def _primary_ladder(self):
        lg_pri = LevelGroup.objects.create(category=LevelGroupCategory.PRIMARY, name='Primary')
        p4 = SchoolClass.objects.create(level_group=lg_pri, name='Primary 4', code='PR4', order=4)
        p5 = SchoolClass.objects.create(level_group=lg_pri, name='Primary 5', code='PR5', order=5)
        arm_p4 = ClassArm.objects.create(school_class=p4, arm_name='Gold')
        arm_p5 = ClassArm.objects.create(school_class=p5, arm_name='Gold')
        return arm_p4, arm_p5

    def test_promotion_advances_pupil_to_next_class(self):
        """A pupil meeting the pass mark moves up to the next class at session end."""
        arm_p4, arm_p5 = self._primary_ladder()
        self.student.current_arm = arm_p4
        self.student.save()
        summary = TermResultSummary.objects.create(
            student=self.student, term_session=self.term_session, average=Decimal('65.00')
        )

        apply_promotion(self.session)

        self.student.refresh_from_db()
        summary.refresh_from_db()
        self.assertEqual(self.student.current_arm, arm_p5)
        self.assertEqual(summary.promotion_status, PromotionStatus.PROMOTED)

    def test_promotion_repeats_low_performer(self):
        """A pupil below the pass mark stays in the same class."""
        arm_p4, _ = self._primary_ladder()
        self.student.current_arm = arm_p4
        self.student.save()
        summary = TermResultSummary.objects.create(
            student=self.student, term_session=self.term_session, average=Decimal('28.00')
        )

        apply_promotion(self.session)

        self.student.refresh_from_db()
        summary.refresh_from_db()
        self.assertEqual(self.student.current_arm, arm_p4)
        self.assertEqual(summary.promotion_status, PromotionStatus.REPEAT)

    def test_promotion_override_promotes_low_performer(self):
        """An administrator can force-promote a pupil below the pass mark."""
        arm_p4, arm_p5 = self._primary_ladder()
        self.student.current_arm = arm_p4
        self.student.save()
        summary = TermResultSummary.objects.create(
            student=self.student, term_session=self.term_session, average=Decimal('28.00')
        )

        apply_promotion(self.session, [self.student.id])

        self.student.refresh_from_db()
        summary.refresh_from_db()
        self.assertEqual(self.student.current_arm, arm_p5)
        self.assertEqual(summary.promotion_status, PromotionStatus.PROMOTED)

    def test_promotion_crosses_section_boundary(self):
        """The final class of a section advances to the first class of the next section."""
        lg_pri = LevelGroup.objects.create(category=LevelGroupCategory.PRIMARY, name='Primary')
        p6 = SchoolClass.objects.create(level_group=lg_pri, name='Primary 6', code='PR6', order=6)
        arm_p6 = ClassArm.objects.create(school_class=p6, arm_name='Gold')

        lg_jss = LevelGroup.objects.create(category=LevelGroupCategory.JSS, name='Junior Secondary')
        jss1 = SchoolClass.objects.create(level_group=lg_jss, name='JSS 1', code='JS1', order=7)
        arm_jss1 = ClassArm.objects.create(school_class=jss1, arm_name='Gold')

        self.student.current_arm = arm_p6
        self.student.save()
        TermResultSummary.objects.create(
            student=self.student, term_session=self.term_session, average=Decimal('55.00')
        )

        apply_promotion(self.session)

        self.student.refresh_from_db()
        self.assertEqual(self.student.current_arm, arm_jss1)
        self.assertEqual(next_school_class(p6), jss1)  # P6 rolls over into the JSS section

    def test_final_class_pupil_graduates(self):
        """A pupil in the final class of the school graduates instead of moving up."""
        ss2 = SchoolClass.objects.create(level_group=self.lg_ss, name='SS 2', code='SS2', order=2)
        arm_ss2 = ClassArm.objects.create(school_class=ss2, arm_name='Science')
        self.student.current_arm = arm_ss2
        self.student.save()
        summary = TermResultSummary.objects.create(
            student=self.student, term_session=self.term_session, average=Decimal('70.00')
        )

        apply_promotion(self.session)

        self.student.refresh_from_db()
        summary.refresh_from_db()
        self.assertEqual(self.student.current_arm, arm_ss2)
        self.assertEqual(summary.promotion_status, PromotionStatus.GRADUATED)

    def test_promotion_preview_matches_decision(self):
        """The preview lists the proposed decision used when applying promotion."""
        arm_p4, _ = self._primary_ladder()
        self.student.current_arm = arm_p4
        self.student.save()
        TermResultSummary.objects.create(
            student=self.student, term_session=self.term_session, average=Decimal('65.00')
        )

        rows = build_promotion_preview(self.session)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['proposed_status'], PromotionStatus.PROMOTED)
        self.assertEqual(rows[0]['average'], 65.0)

    def test_promotion_view_access_and_apply(self):
        """Admins reach and run the promotion page; students are blocked."""
        arm_p4, arm_p5 = self._primary_ladder()
        self.student.current_arm = arm_p4
        self.student.save()
        TermResultSummary.objects.create(
            student=self.student, term_session=self.term_session, average=Decimal('60.00')
        )

        # Students are redirected away.
        self.client.force_login(self.student_user)
        self.assertEqual(self.client.get(reverse('portal:promotion')).status_code, 302)

        # Admin sees the preview and can run promotion.
        self.client.force_login(self._make_admin(username='promo-admin@calischools.ng', role='PRINCIPAL'))
        self.assertEqual(self.client.get(reverse('portal:promotion')).status_code, 200)

        response = self.client.post(reverse('portal:promotion'), {'session': self.session.id})
        self.assertEqual(response.status_code, 302)

        self.student.refresh_from_db()
        self.assertEqual(self.student.current_arm, arm_p5)

    # ------------------------------------------------------------------
    # Form teacher broadsheet (master sheet)
    # ------------------------------------------------------------------
    def _primary_class_with_data(self):
        lg_pri = LevelGroup.objects.create(category=LevelGroupCategory.PRIMARY, name='Primary')
        p1 = SchoolClass.objects.create(level_group=lg_pri, name='Primary 1', code='PRI1', order=1)
        arm = ClassArm.objects.create(school_class=p1, arm_name='Gold')

        math = Subject.objects.create(level_group=lg_pri, name='Mathematics', code='PRI-MTH')
        eng = Subject.objects.create(level_group=lg_pri, name='English Language', code='PRI-ENG')
        sheet_math = ScoreSheet.objects.create(term_session=self.term_session, class_arm=arm, subject=math, status=ResultStatus.DRAFT)
        sheet_eng = ScoreSheet.objects.create(term_session=self.term_session, class_arm=arm, subject=eng, status=ResultStatus.DRAFT)

        self.student.current_arm = arm
        self.student.save()
        StudentScore.objects.create(score_sheet=sheet_math, student=self.student, ca1=Decimal('20'), ca2=Decimal('20'), exam=Decimal('50'))  # 90
        StudentScore.objects.create(score_sheet=sheet_eng, student=self.student, ca1=Decimal('15'), ca2=Decimal('15'), exam=Decimal('40'))  # 70

        u2 = User.objects.create_user(username='CALI/2026/998', first_name='Ngozi', last_name='Eze', role='STUDENT')
        p2 = StudentProfile.objects.create(user=u2, admission_number='CALI/2026/998', current_arm=arm)
        StudentScore.objects.create(score_sheet=sheet_math, student=p2, ca1=Decimal('10'), ca2=Decimal('10'), exam=Decimal('30'))  # 50
        StudentScore.objects.create(score_sheet=sheet_eng, student=p2, ca1=Decimal('10'), ca2=Decimal('10'), exam=Decimal('20'))  # 40

        return arm

    def _broadsheet_url(self, arm):
        return reverse('results:broadsheet', kwargs={
            'term_session_id': self.term_session.id,
            'class_arm_id': arm.id,
        })

    def test_broadsheet_shows_subjects_totals_average_and_position(self):
        """A form teacher sees every subject column plus totals, average and position."""
        arm = self._primary_class_with_data()
        teacher = User.objects.create_user(username='form@calischools.ng', email='form@calischools.ng', role='CLASS_TEACHER')
        arm.class_teacher = teacher
        arm.save()
        self.client.force_login(teacher)

        response = self.client.get(self._broadsheet_url(arm))
        self.assertEqual(response.status_code, 200)

        # Subject columns present with the CA / Exam / Total breakdown.
        self.assertContains(response, 'Mathematics')
        self.assertContains(response, 'English Language')
        self.assertContains(response, '1st CA')
        self.assertContains(response, '2nd CA')
        self.assertContains(response, 'Exam</th>')
        self.assertContains(response, '90.00')  # Mathematics total (20 + 20 + 50)
        # Leading pupil: 90 + 70 = 160 total, 80 average, rank 1.
        self.assertContains(response, '160.00')
        self.assertContains(response, '80.00')
        self.assertContains(response, 'Pos</th>')  # position column shown for Primary

    def test_broadsheet_blocks_non_form_teacher(self):
        """A teacher who is not the form teacher of the arm is refused."""
        arm = self._primary_class_with_data()
        other = User.objects.create_user(username='other@calischools.ng', email='other@calischools.ng', role='CLASS_TEACHER')
        self.client.force_login(other)

        response = self.client.get(self._broadsheet_url(arm))
        self.assertEqual(response.status_code, 403)

    def test_broadsheet_admin_can_view_any_arm(self):
        """Administrators can open the broadsheet for any class arm."""
        arm = self._primary_class_with_data()
        self.client.force_login(self._make_admin(role='PRINCIPAL'))

        response = self.client.get(self._broadsheet_url(arm))
        self.assertEqual(response.status_code, 200)

    def test_broadsheet_ss_is_grade_based(self):
        """Senior Secondary broadsheets show grades but no position column."""
        self.client.force_login(self._make_admin(role='PRINCIPAL'))

        response = self.client.get(self._broadsheet_url(self.arm))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Grade</th>')
        self.assertNotContains(response, 'Pos</th>')

    # ------------------------------------------------------------------
    # Score entry limits (CA max 20, Exam max 60)
    # ------------------------------------------------------------------
    def _cell_url(self):
        return reverse('assessments:update-score-cell', args=[self.score_entry.id])

    def test_score_entry_ca_over_limit_resets_to_zero(self):
        """Entering a CA above the max wipes the entry to zero and signals the teacher."""
        self.client.force_login(self.teacher_user)
        response = self.client.post(self._cell_url(), {'field': 'ca1', 'value': '200'})

        self.assertEqual(response.status_code, 200)
        self.score_entry.refresh_from_db()
        self.assertEqual(self.score_entry.ca1, Decimal('0.00'))
        self.assertContains(response, 'Input correct score')
        self.assertIn('score-error', response.headers.get('HX-Trigger', ''))

    def test_score_entry_exam_over_limit_resets_to_zero(self):
        """Entering an exam score above the max wipes the entry to zero."""
        self.client.force_login(self.teacher_user)
        response = self.client.post(self._cell_url(), {'field': 'exam', 'value': '480'})

        self.assertEqual(response.status_code, 200)
        self.score_entry.refresh_from_db()
        self.assertEqual(self.score_entry.exam, Decimal('0.00'))
        self.assertContains(response, 'Input correct score')

    def test_score_entry_within_limit_is_saved(self):
        """A valid score at the boundary is stored and the total recalculated."""
        self.client.force_login(self.teacher_user)
        response = self.client.post(self._cell_url(), {'field': 'exam', 'value': '60'})

        self.assertEqual(response.status_code, 200)
        self.score_entry.refresh_from_db()
        self.assertEqual(self.score_entry.exam, Decimal('60.00'))
        self.assertEqual(self.score_entry.total, Decimal('90.00'))  # 15 + 15 + 60
        self.assertNotIn('score-error', response.headers.get('HX-Trigger', ''))

    # ------------------------------------------------------------------
    # Section-driven teacher onboarding (Primary / Secondary dual roles)
    # ------------------------------------------------------------------
    def _primary_subject_setup(self, count=3):
        """Create a Primary section with arms and subjects, plus a rogue SS subject."""
        lg_pri = LevelGroup.objects.create(
            category=LevelGroupCategory.PRIMARY, name='Primary',
            ca1_max=10, ca2_max=10, exam_max=80, enable_positions=True,
        )
        pri_class = SchoolClass.objects.create(level_group=lg_pri, name='Primary 4', code='PRI-4', order=4)
        pri_arm = ClassArm.objects.create(school_class=pri_class, arm_name='Gold')
        pri_subjects = [
            Subject.objects.create(level_group=lg_pri, name=f'Primary Subject {i}', code=f'PRI-{i}')
            for i in range(count)
        ]
        # A non-Primary subject that must never be auto-assigned to a Primary teacher.
        Subject.objects.create(level_group=self.lg_ss, name='Extra SS Subject', code='SS-EXT', is_active=True)
        return pri_arm, pri_subjects

    def test_secondary_teacher_can_hold_dual_form_and_subject_role(self):
        """A secondary teacher can be both form teacher and subject teacher at once."""
        self.client.force_login(self._make_admin(username='dual-admin@calischools.ng'))

        response = self.client.post(reverse('portal:teachers'), {
            'first_name': 'Dapo',
            'last_name': 'Adeleke',
            'section': 'SECONDARY',
            'teacher_roles': ['FORM_TEACHER', 'SUBJECT_TEACHER'],
            'class_arm': self.arm.id,
            'subjects': [self.subject.id],
        })
        self.assertEqual(response.status_code, 200)

        creds = response.context['new_credentials']
        teacher = User.objects.get(username=creds['identifier'])
        self.assertEqual(teacher.role, 'CLASS_TEACHER')
        self.assertEqual(teacher.teacher_section, 'SECONDARY')
        self.assertTrue(teacher.is_form_teacher)
        self.assertTrue(teacher.is_subject_teacher)
        self.assertTrue(teacher.subjects_taught.filter(id=self.subject.id).exists())

        self.arm.refresh_from_db()
        self.assertEqual(self.arm.class_teacher_id, teacher.pk)
        self.assertEqual(creds['assigned_arm'], str(self.arm))
        self.assertEqual(creds['subject_count'], 1)

    def test_secondary_subject_teacher_only_is_not_a_form_teacher(self):
        """A secondary subject teacher without the form role is not attached to an arm."""
        self.client.force_login(self._make_admin(username='subj-admin@calischools.ng'))

        response = self.client.post(reverse('portal:teachers'), {
            'first_name': 'Nkem',
            'last_name': 'Obi',
            'section': 'SECONDARY',
            'teacher_roles': ['SUBJECT_TEACHER'],
            'subjects': [self.subject.id],
        })
        self.assertEqual(response.status_code, 200)

        creds = response.context['new_credentials']
        teacher = User.objects.get(username=creds['identifier'])
        self.assertEqual(teacher.role, 'SUBJECT_TEACHER')
        self.assertFalse(teacher.is_form_teacher)
        self.assertEqual(creds['assigned_arm'], None)
        self.assertEqual(creds['subject_count'], 1)

    def test_secondary_onboarding_requires_at_least_one_role(self):
        """Onboarding a secondary teacher without ticking a role is rejected."""
        self.client.force_login(self._make_admin(username='norole-admin@calischools.ng'))
        before = User.objects.count()

        response = self.client.post(reverse('portal:teachers'), {
            'first_name': 'No', 'last_name': 'Role', 'section': 'SECONDARY',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['new_credentials'])
        self.assertEqual(User.objects.count(), before)

    def test_primary_teacher_is_assigned_every_primary_subject(self):
        """Primary onboarding auto-assigns the full Primary subject set."""
        _, pri_subjects = self._primary_subject_setup()
        self.client.force_login(self._make_admin(username='pri-admin@calischools.ng'))

        response = self.client.post(reverse('portal:teachers'), {
            'first_name': 'Funke', 'last_name': 'Adebayo', 'section': 'PRIMARY',
        })
        self.assertEqual(response.status_code, 200)

        creds = response.context['new_credentials']
        teacher = User.objects.get(username=creds['identifier'])
        self.assertEqual(teacher.role, 'SUBJECT_TEACHER')
        self.assertEqual(teacher.teacher_section, 'PRIMARY')
        self.assertEqual(teacher.subjects_taught.count(), len(pri_subjects))
        for subject in pri_subjects:
            self.assertTrue(teacher.subjects_taught.filter(id=subject.id).exists())
        # Subjects from other sections are never attached.
        self.assertFalse(teacher.subjects_taught.filter(level_group__category='SS').exists())
        self.assertEqual(creds['subject_count'], len(pri_subjects))

    def test_primary_teacher_can_also_be_form_teacher(self):
        """A Primary teacher may additionally be the form teacher of an arm."""
        pri_arm, pri_subjects = self._primary_subject_setup()
        self.client.force_login(self._make_admin(username='pri-form-admin@calischools.ng'))

        response = self.client.post(reverse('portal:teachers'), {
            'first_name': 'Kemi', 'last_name': 'Bello',
            'section': 'PRIMARY', 'teacher_roles': ['FORM_TEACHER'], 'class_arm': pri_arm.id,
        })
        self.assertEqual(response.status_code, 200)

        creds = response.context['new_credentials']
        teacher = User.objects.get(username=creds['identifier'])
        self.assertEqual(teacher.role, 'CLASS_TEACHER')
        pri_arm.refresh_from_db()
        self.assertEqual(pri_arm.class_teacher_id, teacher.pk)
        self.assertTrue(teacher.is_subject_teacher)
        self.assertEqual(teacher.subjects_taught.count(), len(pri_subjects))

    def test_secondary_onboarding_can_offer_subject_from_bank(self):
        """A curriculum-bank subject picked during onboarding is offered and assigned."""
        master = MasterSubjectBank.objects.create(
            name='Further Mathematics', code='F-MTH', level_category=LevelGroupCategory.SS
        )
        self.client.force_login(self._make_admin(username='bank-admin@calischools.ng'))

        response = self.client.post(reverse('portal:teachers'), {
            'first_name': 'Bola', 'last_name': 'Ige',
            'section': 'SECONDARY', 'teacher_roles': ['SUBJECT_TEACHER'],
            'bank_subjects': [master.id],
        })
        self.assertEqual(response.status_code, 200)

        creds = response.context['new_credentials']
        teacher = User.objects.get(username=creds['identifier'])
        offered = Subject.objects.get(level_group=self.lg_ss, name='Further Mathematics')
        self.assertTrue(offered.is_active)
        self.assertEqual(offered.master_subject_id, master.id)
        self.assertTrue(teacher.subjects_taught.filter(id=offered.id).exists())
        self.assertEqual(creds['subject_count'], 1)

    def test_primary_onboarding_offers_bank_subject_and_assigns_it(self):
        """A bank subject picked for a Primary teacher is offered and included."""
        _, pri_subjects = self._primary_subject_setup()
        master = MasterSubjectBank.objects.create(
            name='Primary Further Studies', code='PRI-FS', level_category=LevelGroupCategory.PRIMARY
        )
        self.client.force_login(self._make_admin(username='pri-bank-admin@calischools.ng'))

        response = self.client.post(reverse('portal:teachers'), {
            'first_name': 'Ada', 'last_name': 'Nwosu',
            'section': 'PRIMARY', 'bank_subjects': [master.id],
        })
        self.assertEqual(response.status_code, 200)

        creds = response.context['new_credentials']
        teacher = User.objects.get(username=creds['identifier'])
        offered = Subject.objects.get(level_group__category='PRIMARY', name='Primary Further Studies')
        self.assertTrue(offered.is_active)
        self.assertTrue(teacher.subjects_taught.filter(id=offered.id).exists())
        # The auto-assigned Primary set plus the newly offered bank subject.
        self.assertEqual(teacher.subjects_taught.count(), len(pri_subjects) + 1)


class EmailNotificationTestCase(TestCase):
    """Transactional email is sent on the three tracked notification events."""

    def setUp(self):
        self.client = Client()
        self.session = AcademicSession.objects.create(
            name='2030/2031', start_date='2030-09-01', end_date='2031-07-20', is_active=True
        )
        self.term_session = TermSession.objects.create(
            session=self.session, term=AcademicTerm.FIRST, is_current=True
        )
        self.level = LevelGroup.objects.create(
            category=LevelGroupCategory.SS, name='Senior Secondary',
            ca1_max=20, ca2_max=20, exam_max=60,
        )
        self.school_class = SchoolClass.objects.create(
            level_group=self.level, name='SS 1', code='SS1'
        )
        self.arm = ClassArm.objects.create(school_class=self.school_class, arm_name='Gold')

        self.student_user = User.objects.create_user(
            username='CALI/2030/001', first_name='Ada', last_name='Bakare', role='STUDENT'
        )
        self.student = StudentProfile.objects.create(
            user=self.student_user, admission_number='CALI/2030/001', current_arm=self.arm
        )
        self.guardian = User.objects.create_user(
            username='08031112222', email='guardian@example.com',
            first_name='Bola', last_name='Bakare', role='PARENT',
        )
        ParentStudentLink.objects.create(student=self.student, parent=self.guardian)

    def _admin(self):
        return User.objects.create_user(
            username='notify-admin@example.com', email='notify-admin@example.com',
            role='SUPER_ADMIN', is_staff=True,
        )

    def test_staff_onboarding_emails_credentials(self):
        """Onboarding a teacher with an email sends their staff ID and password."""
        self.client.force_login(self._admin())
        response = self.client.post(reverse('portal:teachers'), {
            'first_name': 'Ngozi', 'last_name': 'Balogun',
            'email': 'ngozi@example.com', 'role': 'CLASS_TEACHER',
        })
        self.assertEqual(response.status_code, 200)

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ['ngozi@example.com'])
        staff_id = response.context['new_credentials']['identifier']
        self.assertIn(staff_id, message.body)

    def test_staff_onboarding_without_email_sends_nothing(self):
        """No email address means no notification, and no error."""
        self.client.force_login(self._admin())
        response = self.client.post(reverse('portal:teachers'), {
            'first_name': 'No', 'last_name': 'Email', 'role': 'CLASS_TEACHER',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)

    def test_fee_clearance_toggle_emails_guardians(self):
        """Toggling fee clearance notifies every guardian with an address."""
        self.client.force_login(self._admin())
        response = self.client.post(
            reverse('finance:toggle-clearance', args=[self.student.id])
        )
        self.assertEqual(response.status_code, 302)

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ['guardian@example.com'])
        self.assertIn('CALI/2030/001', message.body)

    def test_publish_results_marks_and_emails_guardians(self):
        """Publishing a term flags the summary and emails each pupil's guardians."""
        summary = TermResultSummary.objects.create(
            student=self.student, term_session=self.term_session, average=Decimal('72.00'),
        )
        call_command('publish_results', self.term_session.id)

        summary.refresh_from_db()
        self.assertTrue(summary.is_published)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('guardian@example.com', mail.outbox[0].to)

    def test_publish_results_no_email_flag_skips_sending(self):
        """--no-email still publishes the results but sends nothing."""
        summary = TermResultSummary.objects.create(
            student=self.student, term_session=self.term_session, average=Decimal('72.00'),
        )
        call_command('publish_results', self.term_session.id, no_email=True)

        summary.refresh_from_db()
        self.assertTrue(summary.is_published)
        self.assertEqual(len(mail.outbox), 0)
