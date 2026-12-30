const { Router } = require('express');
const { adminAuth, adminReadLimiter, adminWriteLimiter } = require('../middleware/adminAuth');
const c = require('../controllers/adminController');
const { getTraffic } = require('../controllers/trafficController');

// Mounted at /api/admin (see docs/ADMIN_API.md). Every route: rate limit → token → handler.
const router = Router();
router.use(adminReadLimiter, adminAuth);

router.get('/session', c.session);
router.get('/overview', c.overview);
router.get('/traffic', getTraffic);

router.post('/:college/cache/clear', adminWriteLimiter, c.withCollege, c.clearCache);
router.post('/:college/stats/recompute', adminWriteLimiter, c.withCollege, c.recompute);

router.get('/:college/students', c.withCollege, c.searchStudents);
router.post('/:college/students/{*wildcard}/reset-views', adminWriteLimiter, c.withCollege, c.extractRollNo, c.resetViews);
router.get('/:college/students/{*wildcard}', c.withCollege, c.extractRollNo, c.getStudent);
router.patch('/:college/students/{*wildcard}', adminWriteLimiter, c.withCollege, c.extractRollNo, c.patchStudent);

router.get('/:college/subjects', c.withCollege, c.listSubjects);
router.patch('/:college/subjects/:code', adminWriteLimiter, c.withCollege, c.patchSubject);

module.exports = router;
